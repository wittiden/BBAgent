import React, { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import './style.css';

type Session = { csrf: string; demo: boolean; can_sign: boolean; balance: string | null };
type Payment = {
  id: string; version: number; recipient: string; account: string; purpose: string;
  amount: string; fee: string; total: string; currency: string;
  document_id?: string; min_balance?: string;
  recipient_account?: string; created_at?: string;
  recipient_account_check?: { status: 'NO_HISTORY' | 'UNCHANGED' | 'CHANGED'; previous_account?: string; source_document_id?: string };
  policy_checks?: { rule_id?: string; severity?: string; reason?: string; status?: string }[];
};
type MxReceipt = { id?: string; type?: string; message_type?: string; status?: string; at?: string; reason?: string; stage?: string; receipt_id?: string };
type ReconciliationEntry = { status: string; at?: string; note?: string };
type PaymentStatusEntry = { version: number; code: string; label: string; at?: string };
type AccountBalance = { account_id?: string; available?: string; balance?: string; currency?: string };
type BankResult = AccountBalance & {
  stage?: string; reason?: string; reason_code?: string; next_step?: string; reconciliation?: string;
  document_id?: string; display_status?: string; document_date?: string; signed_at?: string;
  bank_accepted_at?: string; settled_at?: string; credited_at?: string; returned_at?: string;
  receipts?: MxReceipt[]; mx_events?: MxReceipt[]; reconciliation_history?: ReconciliationEntry[];
  operation?: string; accounts?: AccountBalance[];
};
type SourceItem = {
  id: string; type?: string; label?: string; recipient?: string; date?: string;
  amount?: string; currency?: string; purpose?: string; step_id?: string; operation?: string;
  version?: string; source_ref?: string;
};
type ChoiceItem = { id?: string; label: string; message?: string };
type TraceStep = {
  step_id?: string; operation: string; outcome: string; status?: string; at?: string; actor_id?: string;
  purpose?: string; arguments?: Record<string, unknown>; duration_ms?: number; actor?: string;
  rule_ids?: string[]; evidence?: string[];
};
type PlanStep = { id: string; label: string; status: 'pending' | 'in_progress' | 'completed' | 'failed' };
type AuditEntry = {
  at?: string; actor?: string; action: string; rule_ids?: string[]; duration_ms?: number;
  details?: Record<string, unknown>;
};
type ForecastComponent = {
  label?: string; name?: string; amount?: string; currency?: string; type?: string; source?: string;
};
type Forecast = {
  currency: string; balance: string; incoming: string; outgoing: string; expected: string;
  horizon: string; balance_date?: string; target_date?: string;
  assumptions: string[]; gaps: string[]; sources?: string[];
  shortfall_amount?: string; components?: ForecastComponent[];
};
type Run = {
  run_id: string; version: number; trace_id: string; message?: string; status: string; answer: string;
  bank_status?: string; document_date?: string; signed_at?: string; bank_accepted_at?: string;
  confirmed_at?: string; next_step?: string; balance?: string; payment?: Payment;
  bank_result?: BankResult;
  payment_history?: PaymentStatusEntry[];
  sources?: SourceItem[];
  choices?: ChoiceItem[];
  trace?: TraceStep[];
  plan?: PlanStep[];
  audit?: AuditEntry[];
  forecast?: Forecast;
  activity?: 'assistant' | 'bank' | 'rules' | 'draft';
  stages?: { code: string; at?: string }[];
};
type DocumentFields = { recipient: string; amount: string; currency: string; purpose: string };
type MxEntry = Partial<DocumentFields> & {
  id?: string; account?: string; status?: string; reasons?: string[]; reference_id?: string; reference_format?: string;
  status_counts?: { status: string; count: number }[];
};
type MxDocument = {
  format: string; id: string; created_at: string; groups: MxEntry[]; transactions: MxEntry[];
  totals: { currency: string; amount: string }[]; warnings: string[];
  amount_count: number;
};
type RecognizedDocument = { text: string; fields: Partial<DocumentFields>; method: 'text' | 'ocr' | 'mx'; mx?: MxDocument };
type DocumentReview =
  | { status: 'reading'; name: string }
  | { status: 'failed'; name: string; error: string }
  | { status: 'ready'; name: string; text: string; fields: DocumentFields; mx?: MxDocument; canUseFields: boolean }
  | { status: 'inserted'; name: string };
type Challenge = { token: string; demo_code?: string; phone_masked?: string };

async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, { ...init, credentials: 'same-origin' });
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(typeof data.detail === 'string' ? data.detail : 'Не удалось выполнить запрос. Попробуйте ещё раз.');
  }
  return response.json();
}

function money(amount: string, currency = 'BYN') {
  const parsed = /^(-?)(\d+)(?:\.(\d+))?$/.exec(amount);
  if (!parsed) return amount + ' ' + currency;
  const [, sign, units, fraction = ''] = parsed;
  return sign + BigInt(units).toLocaleString('ru-BY') + ',' + fraction.padEnd(2, '0') + '\u00a0' + currency;
}

function maskAccount(value?: string) {
  if (!value) return value;
  const digits = value.replace(/\s/g, '');
  if (/^\d{9,}$/.test(digits)) return `${digits.slice(0, 4)}****${digits.slice(-4)}`;
  if (/^[A-Z]{2}\d{2}[A-Z0-9]{10,30}$/i.test(digits)) return `${digits.slice(0, 4)}****${digits.slice(-4)}`;
  return value;
}

function compactArguments(value: Record<string, unknown>) {
  const parts = Object.entries(value).slice(0, 6).map(([key, item]) => {
    const raw = typeof item === 'string' ? item : JSON.stringify(item);
    const text = key.toLowerCase().includes('account') ? (maskAccount(raw) ?? raw) : raw;
    return `${key}=${text.length > 80 ? text.slice(0, 80) + '…' : text}`;
  });
  return parts.join(', ');
}

function BalanceSummary({ bank }: { bank: BankResult }) {
  const balances = (bank.accounts?.length ? bank.accounts : [bank]).filter(account => account.available != null || account.balance != null);
  if (!balances.length) return null;
  return <section className="money-summary forecast-summary" aria-label="Доступные средства">
    {balances.map(({ account_id, available, balance, currency }, index) => <div key={account_id ?? index}>
      <span>{account_id ? `Доступно на счёте ${account_id}` : 'Доступно на счёте'}</span>
      <strong>{money(String(available ?? balance), currency)}</strong>
    </div>)}
  </section>;
}

const activityLabels = {
  assistant: 'Помощник анализирует запрос…',
  bank: 'Получаем данные из банка…',
  rules: 'Проверяем банковские правила…',
  draft: 'Готовим черновик платежа…',
} as const;
const runLabels: Record<string, string> = {
  working: 'Запрос получен', submitting: 'Ожидаем ответ банка…', waiting_documents: 'Банк ожидает документы',
  waiting_confirmation: 'Ждёт подтверждения', clarify: 'Требуется уточнение',
  complete: 'Завершён', answered: 'Завершён', cancelled: 'Отменён', failed: 'Не выполнен',
};
const stageLabels: Record<string, string> = { ...runLabels, ...activityLabels };
const planStatusLabels: Record<PlanStep['status'], string> = {
  pending: 'ожидает', in_progress: 'выполняется', completed: 'готово', failed: 'ошибка',
};
const auditActorLabels: Record<string, string> = {
  user: 'Пользователь', agent: 'Агент', bank: 'Банк', knowledge: 'Справочник', coordinator: 'Координатор',
};
const voiceStages = {
  uploading: 'Отправляем запись…', uploaded: 'Запись получена…',
  decoding: 'Подготавливаем звук…', recognizing: 'Распознаём речь…',
} as const;
type VoiceStage = keyof typeof voiceStages;
const pendingStatuses = ['working', 'submitting', 'waiting_confirmation', 'waiting_documents'];
const mxLabels: Record<string, string> = {
  'pain.001.001.09': 'Платёжное поручение',
  'pacs.008.001.08': 'Межбанковский перевод',
  'pacs.002.001.10': 'Отчёт о статусе платежа',
  'pacs.004.001.09': 'Сообщение о возврате',
};
const mxStatusLabels: Record<string, string> = {
  RCVD: 'Получен', ACTC: 'Прошёл техническую проверку', ACCP: 'Принят после проверки реквизитов',
  ACSP: 'Принят к расчёту', ACSC: 'Расчёт завершён', ACCC: 'Зачислен получателю',
  PDNG: 'Ожидает обработки', RJCT: 'Отклонён', PART: 'Принят частично',
};

function MxReport({ mx }: { mx: MxDocument }) {
  const isStatusReport = mx.format === 'pacs.002.001.10';
  const amountLabel = mx.format === 'pacs.004.001.09' ? 'К возврату по MX'
    : isStatusReport ? 'Сумма исходных операций' : 'Сумма операций по MX';
  return <section className="mx-report" aria-label="Отчёт MX">
    <h3>{mxLabels[mx.format] ?? 'Документ MX'}</h3>
    <p className="hint"><code>{mx.format}</code> · {formatTimestamp(mx.created_at)}</p>
    <p className="hint">Номер сообщения <code>{mx.id}</code></p>
    <p className="hint">Загруженный файл · Операций: {mx.transactions.length}{mx.groups.length > 0 && ` · Групп: ${mx.groups.length}`}</p>
    {!!mx.totals?.length && <div className="money-summary forecast-summary" aria-label={amountLabel}>
      {mx.totals.map(({ currency, amount }) => <div key={currency}>
        <span>{amountLabel}</span><strong>{money(amount, currency)}</strong>
      </div>)}
    </div>}
    {mx.amount_count > 0 && mx.amount_count < mx.transactions.length &&
      <p className="hint">Суммы указаны для {mx.amount_count} из {mx.transactions.length} операций.</p>}
    {mx.warnings?.map(warning => <p key={warning} className="mx-warning">{warning}</p>)}
    {mx.transactions.length === 0 && mx.groups.length === 0 && <p className="hint">В файле нет отдельных записей об операциях.</p>}
    {[...mx.groups.map(entry => ({ entry, label: 'Группа' })), ...mx.transactions.map(entry => ({ entry, label: 'Операция' }))]
      .map(({ entry, label }, index) => <section key={index} className="mx-entry">
        <h4>{label}{entry.id && <> <code>{entry.id}</code></>}</h4>
        {entry.status ? <p><span className="status" data-mx-status={entry.status}>{mxStatusLabels[entry.status] ?? 'Код статуса MX'} · {entry.status}</span></p>
          : isStatusReport && <p className="hint">Статус этой записи в файле отсутствует.</p>}
        {entry.reference_format && <p className="hint">Исходный формат <code>{entry.reference_format}</code></p>}
        {entry.reference_id && <p className="hint">Исходное сообщение <code>{entry.reference_id}</code></p>}
        {entry.recipient && <p>Получатель · {entry.recipient}</p>}
        {entry.account && <p className="hint">Счёт · <code>{entry.account}</code></p>}
        {entry.purpose && <p>Назначение · {entry.purpose}</p>}
        {entry.amount && <p className="mx-amount">{money(entry.amount, entry.currency)}</p>}
        {entry.status_counts?.map(({ status, count }, index) =>
          <p key={index}>{mxStatusLabels[status] ?? 'Код статуса MX'} · {status} · {count}</p>)}
        {entry.reasons?.map((reason, reasonIndex) => <p key={reasonIndex}>Причина по MX · {reason}</p>)}
      </section>)}
  </section>;
}

function ProgressiveAnswer({ text, animate, onComplete }: { text: string; animate: boolean; onComplete: () => void }) {
  const completion = useRef(onComplete);
  const [offset, setOffset] = useState(animate ? 0 : text.length);
  useEffect(() => {
    if (!animate || window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      setOffset(text.length);
      completion.current();
      return;
    }
    const characters = typeof Intl.Segmenter === 'function'
      ? Array.from(new Intl.Segmenter('ru').segment(text), part => part.segment) : Array.from(text);
    let end = 0;
    const offsets = characters.map(character => end += character.length);
    const start = performance.now();
    const delay = Math.min(22, 2400 / Math.max(1, offsets.length));
    let frame = 0;
    function reveal(now: number) {
      const count = Math.min(offsets.length, 1 + Math.floor((now - start) / delay));
      setOffset(offsets[count - 1] ?? 0);
      if (count < offsets.length) frame = requestAnimationFrame(reveal);
      else completion.current();
    }
    frame = requestAnimationFrame(reveal);
    return () => cancelAnimationFrame(frame);
  }, [text, animate]);
  return <p className="answer-text" aria-live="polite" aria-busy={offset < text.length}>{text.slice(0, offset)}</p>;
}

async function readVoiceResponse(
  response: Response, onPartial: (text: string) => void, onStage: (stage: VoiceStage) => void,
): Promise<string> {
  if (!response.ok || !response.headers.get('content-type')?.includes('application/x-ndjson')) {
    const data = await response.json();
    if (response.ok && typeof data.text === 'string') return data.text;
    throw new Error(data.detail ?? 'Не удалось распознать речь.');
  }
  const reader = response.body?.pipeThrough(new TextDecoderStream()).getReader();
  if (!reader) throw new Error('Ответ распознавания недоступен.');
  let pending = '';
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) throw new Error('Распознавание прервалось. Повторите отправку записи.');
      pending += value;
      const lines = pending.split('\n');
      pending = lines.pop() ?? '';
      for (const line of lines) {
        const event = JSON.parse(line);
        if (event.type === 'final') return event.text;
        if (event.type === 'partial') onPartial(event.text);
        if (event.type === 'status' && Object.hasOwn(voiceStages, event.stage)) onStage(event.stage);
        if (event.type === 'error') throw new Error(event.detail);
      }
    }
  } finally {
    await reader.cancel().catch(() => undefined);
  }
}

const traceLabels: Record<string, string> = {
  ChatSubmitted: 'Запрос получен', Assistant: 'Ответ помощника',
  answer: 'Подготовка ответа', clarify: 'Уточнение реквизитов',
  draft: 'Подготовка черновика', search_rules: 'Проверка банковских правил',
  'bank_read:find_counterparty': 'Поиск получателя в банке',
  'bank_read:get_balance': 'Запрос остатка', 'bank_read:list_accounts': 'Запрос списка счетов',
  'bank_read:get_transactions': 'Чтение банковских документов',
  'bank_read:calculate_forecast': 'Расчёт прогноза',
};

function formatTimestamp(value: string) {
  if (/^\d{2}\.\d{2}\.\d{4}(?:\s+\d{2}:\d{2}:\d{2})?$/.test(value.trim())) {
    return value.trim();
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleString('ru-BY', { timeZone: 'Europe/Minsk' }) + ' (Минск)';
}

function mutate<T>(session: Session, path: string, body: object, method = 'POST', headers: Record<string, string> = {}) {
  return api<T>(path, {
    method,
    headers: {
      'Content-Type': 'application/json',
      'X-CSRF-Token': session.csrf,
      'X-Request-ID': crypto.randomUUID(),
      ...headers,
    },
    body: JSON.stringify(body),
  });
}

const prompts = [
  { icon: 'balance', label: 'Проверить баланс', message: 'Сколько денег на расчётном счёте?' },
  { icon: 'search', label: 'Найти операцию', message: 'Найди последнюю операцию с ООО Альфа' },
  { icon: 'repeat', label: 'Повторить платёж', message: 'Повтори последний платёж ООО Альфа' },
  { icon: 'forecast', label: 'Рассчитать прогноз', message: 'Хватит ли денег к пятнице?' },
] as const;

const iconPaths = {
  balance: 'M3 7h16a2 2 0 0 1 2 2v10H5a2 2 0 0 1-2-2V7Zm0 0a2 2 0 0 1 2-2h13m3 7h-5v3h5',
  search: 'm16 16 4 4M18 11a7 7 0 1 1-14 0 7 7 0 0 1 14 0Z',
  repeat: 'M4 13v-2a5 5 0 0 1 5-5h10m-4-4 4 4-4 4m5 1v2a5 5 0 0 1-5 5H5m4-4-4 4 4 4',
  forecast: 'M4 4v16h16M8 15l4-4 3 2 5-6',
  send: 'M12 19V5m-6 6 6-6 6 6',
  mic: 'M12 3a3 3 0 0 0-3 3v6a3 3 0 0 0 6 0V6a3 3 0 0 0-3-3Zm-7 9a7 7 0 0 0 14 0M12 19v3',
  stop: 'M7 7h10v10H7z',
  attach: 'm8 13 7-7a3 3 0 0 1 4 4l-9 9a5 5 0 0 1-7-7l9-9m-4 14 8-8',
};

function Icon({ name }: { name: keyof typeof iconPaths }) {
  return <svg className="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.65" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d={iconPaths[name]} />
  </svg>;
}

function PaymentCard({ run, payment, session, refresh }: { run: Run; payment: Payment; session: Session; refresh: () => Promise<void> }) {
  const [challenge, setChallenge] = useState<Challenge>();
  const [code, setCode] = useState('');
  const [purpose, setPurpose] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const challengeButton = useRef<HTMLButtonElement>(null);
  const editButton = useRef<HTMLButtonElement>(null);
  const confirmKey = useRef<{ version: number; token: string; code: string; key: string } | null>(null);
  const active = run.status === 'waiting_confirmation';
  const base = '/payments/' + encodeURIComponent(payment.id);
  const fields: [string, string][] = [
    ['Получатель', payment.recipient],
    ...(payment.recipient_account ? [['Счёт получателя', maskAccount(payment.recipient_account) ?? ''] as [string, string]] : []),
    ['Счёт списания', maskAccount(payment.account) ?? payment.account],
    ['Назначение', payment.purpose],
    ['Сумма', money(payment.amount, payment.currency)],
    ['Комиссия', money(payment.fee, payment.currency)],
    ...(payment.min_balance ? [['Неснижаемый остаток', money(payment.min_balance, payment.currency)] as [string, string]] : []),
  ];
  const documentDate = run.document_date ?? run.bank_result?.document_date;
  const signedAt = run.signed_at ?? run.bank_result?.signed_at;
  const bankAcceptedAt = run.bank_accepted_at ?? run.bank_result?.bank_accepted_at;
  const settledAt = run.bank_result?.settled_at;
  const creditedAt = run.bank_result?.credited_at;
  const returnedAt = run.bank_result?.returned_at;
  const nextStep = run.next_step ?? run.bank_result?.next_step;
  const mxReceipts = run.bank_result?.receipts ?? run.bank_result?.mx_events ?? [];
  const reconHistory = run.bank_result?.reconciliation_history ?? [];
  const accountCheck = payment.recipient_account_check;
  const largeAmount = Number(payment.amount) >= 5000;
  const policyWarnings = (payment.policy_checks ?? []).filter(check =>
    check.reason && check.status !== 'PASS' && check.severity !== 'INFO');
  const signature = run.trace?.slice().reverse().find(step => step.operation === 'POST /sign');
  const signatureRejection = run.trace?.slice().reverse().find(step => step.operation === 'POST /sign rejected');

  async function act(action: () => Promise<void>) {
    setBusy(true); setError('');
    try { await action(); } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  }

  function closeChallenge() {
    setChallenge(undefined);
    setCode('');
  }

  useEffect(() => {
    if (error && active && !challenge) challengeButton.current?.focus();
  }, [error, active, challenge]);

  return <section className="payment" data-status={run.status} aria-label="Карточка платежа">
    <div className="cardhead"><strong>Платёж</strong><span className="status" role="status">{active ? runLabels[run.status] : run.bank_status ?? (
      runLabels[run.status] ?? 'Статус уточняется'
    )}</span></div>
    <div className="money-summary"><span>{active ? 'К списанию с комиссией' : 'Сумма платежа с комиссией'}</span><strong>{money(payment.total, payment.currency)}</strong></div>
    <dl>{fields.map(([label, value]) => <React.Fragment key={label}><dt>{label}</dt><dd>{value}</dd></React.Fragment>)}</dl>
    {accountCheck?.status === 'CHANGED' && <p className="recipient-warning">
      Счёт получателя отличается от предыдущего. Подтвердите новые реквизиты у контрагента по известному вам номеру телефона.
    </p>}
    {accountCheck?.status === 'NO_HISTORY' && <p className="recipient-warning">
      Новый получатель: в истории клиента ещё нет исполненных платежей этому контрагенту. Проверьте реквизиты перед подписью.
    </p>}
    {largeAmount && <p className="recipient-warning">
      Крупная сумма: проверьте назначение и получателя перед подтверждением.
    </p>}
    {policyWarnings.map((check, index) => <p className="recipient-warning" key={check.rule_id ?? index}>
      {check.rule_id ? `${check.rule_id}: ` : ''}{check.reason}
    </p>)}
    <details className="mx-details">
      <summary>Объяснить платёж</summary>
      {payment.created_at && <p>Черновик создан {formatTimestamp(payment.created_at)}.</p>}
      <p>Получатель в банковском документе · {payment.recipient}</p>
      {payment.document_id && <p>Банковский документ №{payment.document_id}</p>}
      {accountCheck?.status === 'NO_HISTORY' && <p>В истории клиента ещё нет исполненных платежей этому получателю.</p>}
      {accountCheck?.status === 'UNCHANGED' && <p>Счёт совпадает со счётом из предыдущего исполненного платежа.</p>}
      {accountCheck?.status === 'CHANGED' && <p>Проверка обнаружила смену счёта. Предыдущий счёт · {accountCheck.previous_account}</p>}
      {accountCheck?.source_document_id && <p>Документ для сравнения №{accountCheck.source_document_id}</p>}
      {signature?.actor_id && <p>Подтверждение отправил подписант №{signature.actor_id}{signature.at ? ' · ' + formatTimestamp(signature.at) : ''}.</p>}
      {signatureRejection && <p>Последняя ошибка подписи · {signatureRejection.outcome}</p>}
      {active && <p>Черновик ожидает подтверждения.</p>}
    </details>
    {documentDate && <p className="hint">Дата документа: {formatTimestamp(documentDate)}</p>}
    {signedAt && <p className="hint">Подписан {formatTimestamp(signedAt)}</p>}
    {!signedAt && run.confirmed_at && <p className="hint">Ответ на подпись получен {formatTimestamp(run.confirmed_at)}</p>}
    {bankAcceptedAt && <p className="hint">Принят банком: {formatTimestamp(bankAcceptedAt)}</p>}
    {settledAt && <p className="hint">Расчёт BISS: {formatTimestamp(settledAt)}</p>}
    {creditedAt && <p className="hint">Зачислен: {formatTimestamp(creditedAt)}</p>}
    {returnedAt && <p className="hint">Возврат: {formatTimestamp(returnedAt)}</p>}
    {run.bank_result?.stage && <p className="hint">Этап: {run.bank_result.stage}</p>}
    {run.bank_result?.reconciliation && <p className="hint">Сверка: {run.bank_result.reconciliation}</p>}
    {run.bank_result?.reason && run.bank_result.reason !== run.answer && <p className="hint">{run.bank_result.reason}</p>}
    {nextStep && nextStep !== run.answer && <p className="hint">{nextStep}</p>}
    {!!run.payment_history?.length && <details className="mx-details">
      <summary>История статусов документа</summary>
      <ol>{run.payment_history.map(item => <li key={item.version}>
        <strong>{item.label}</strong> · <code>{item.code}</code>
        {item.at && <span className="hint"> · {formatTimestamp(item.at)}</span>}
      </li>)}</ol>
    </details>}
    {(mxReceipts.length > 0 || reconHistory.length > 0) && <details className="mx-details">
      <summary>MX-квитанции и сверка</summary>
      {mxReceipts.length > 0 && <ul>{mxReceipts.map((item, idx) => <li key={item.id ?? item.receipt_id ?? idx}>
        <strong>{item.message_type ?? item.type ?? item.stage ?? 'MX'}</strong>
        {item.status && <span> · {item.status}</span>}
        {(item.id ?? item.receipt_id) && <code> ({item.id ?? item.receipt_id})</code>}
        {item.at && <span className="hint"> · {formatTimestamp(item.at)}</span>}
        {item.reason && <p className="hint">{item.reason}</p>}
      </li>)}</ul>}
      {reconHistory.length > 0 && <ul>{reconHistory.map((item, idx) => <li key={idx}>
        <strong>Сверка: {item.status}</strong>
        {item.at && <span className="hint"> · {formatTimestamp(item.at)}</span>}
        {item.note && <p className="hint">{item.note}</p>}
      </li>)}</ul>}
    </details>}
    {active && <div>
      {purpose !== undefined ? <form onSubmit={event => {
        event.preventDefault(); void act(async () => {
          await mutate(session, base, { version: payment.version, purpose }, 'PATCH', { 'Idempotency-Key': crypto.randomUUID() });
          setPurpose(undefined); setChallenge(undefined); await refresh();
        });
      }}>
        <label>Назначение платежа<input autoFocus required maxLength={200} value={purpose} onChange={event => setPurpose(event.target.value)} /></label>
        <div className="actions"><button disabled={busy}>Сохранить</button><button type="button" className="plain" disabled={busy} onClick={() => {
          setPurpose(undefined);
          requestAnimationFrame(() => editButton.current?.focus());
        }}>Назад</button></div>
      </form> : challenge ? <form onSubmit={event => {
        event.preventDefault(); void act(async () => {
          if (!confirmKey.current || confirmKey.current.version !== payment.version || confirmKey.current.token !== challenge.token || confirmKey.current.code !== code) {
            confirmKey.current = { version: payment.version, token: challenge.token, code, key: crypto.randomUUID() };
          }
          try {
            await mutate(session, base + '/confirm', { version: payment.version, token: challenge.token, code }, 'POST', { 'Idempotency-Key': confirmKey.current.key });
            confirmKey.current = null;
          } finally { closeChallenge(); }
          await refresh();
        });
      }}>
        <label>SMS-код<input autoFocus required inputMode="numeric" autoComplete="one-time-code" pattern="[0-9]{4}" maxLength={4} value={code} aria-describedby={challenge.demo_code ? 'otp-help-' + payment.id : undefined} onChange={event => setCode(event.target.value)} /></label>
        {challenge.demo_code ? <p className="hint" id={'otp-help-' + payment.id}>Тестовый код: {challenge.demo_code}. Действует 5 минут.</p>
          : <p className="hint">SMS с кодом отправлен{challenge.phone_masked ? ' на ' + challenge.phone_masked : ''}. Действует 5 минут.</p>}
        <div className="actions"><button disabled={busy}>Подписать и отправить</button><button className="plain" type="button" disabled={busy} onClick={() => {
          closeChallenge();
          requestAnimationFrame(() => challengeButton.current?.focus());
        }}>Назад</button></div>
      </form> : <div className="actions">
        {session.can_sign && <button ref={challengeButton} disabled={busy} onClick={() => void act(async () => setChallenge(await mutate<Challenge>(session, base + '/challenge', { version: payment.version }, 'POST', { 'Idempotency-Key': crypto.randomUUID() })))}>Получить SMS-код</button>}
        <button className="plain" ref={editButton} disabled={busy} onClick={() => setPurpose(payment.purpose)}>Изменить</button>
        <button className="text-button" disabled={busy} onClick={() => void act(async () => { await mutate(session, base + '/cancel', { version: payment.version }, 'POST', { 'Idempotency-Key': crypto.randomUUID() }); await refresh(); })}>Отменить платёж</button>
      </div>}
      {!session.can_sign && <p className="hint">У вашей сессии нет права подписи.</p>}
    </div>}
    {error && <p role="alert" className="error">{error}</p>}
  </section>;
}

function App() {
  const [session, setSession] = useState<Session>();
  const [runs, setRuns] = useState<Run[]>([]);
  const [draft, setDraft] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [historyState, setHistoryState] = useState<'loading' | 'ready' | 'error'>('loading');
  const [needsLogin, setNeedsLogin] = useState(false);
  const [redirectLogin, setRedirectLogin] = useState(false);
  const [username, setUsername] = useState('director');
  const [password, setPassword] = useState('');
  const [offline, setOffline] = useState<string[]>([]);
  const [dialogStart, setDialogStart] = useState(() => sessionStorage.getItem('bbagent-previous-run'));
  const [showHistory, setShowHistory] = useState(false);
  const [documentReview, setDocumentReview] = useState<DocumentReview>();
  const recognizingDocument = documentReview?.status === 'reading';
  const [voiceRetry, setVoiceRetry] = useState<Blob>();
  const [partialVoice, setPartialVoice] = useState('');
  const [voiceStage, setVoiceStage] = useState<VoiceStage>('uploading');
  const [spokenRun, setSpokenRun] = useState<string>();
  const [speechLoading, setSpeechLoading] = useState(false);
  const speechAudio = useRef<HTMLAudioElement | null>(null);
  const animatedRuns = useRef(new Set<string>());
  const fileInput = useRef<HTMLInputElement>(null);
  const [recording, setRecording] = useState(false);
  const [transcribing, setTranscribing] = useState(false);
  const [requestingMicrophone, setRequestingMicrophone] = useState(false);
  const mediaRecorder = useRef<MediaRecorder | null>(null);
  const microphone = useRef<MediaStream | null>(null);
  const recordingTimeout = useRef<number | undefined>(undefined);
  const retry = useRef<{ message: string; continuation?: string; key: string }>(null);
  const feed = useRef<HTMLElement>(null);
  const latestTurn = useRef<HTMLElement>(null);
  const composer = useRef<HTMLTextAreaElement>(null);
  const firstInDialog = runs.findIndex(run => run.run_id === dialogStart) + 1;
  const latest = runs.slice(firstInDialog).at(-1)?.run_id;
  const visibleRuns = showHistory ? runs : runs.slice(firstInDialog);
  function turnSteps(run: Run) {
    const steps = run.trace ?? [];
    const start = steps.map(step => step.operation).lastIndexOf('ChatSubmitted');
    return steps.slice(Math.max(0, start));
  }


  useEffect(() => () => {
    window.clearTimeout(recordingTimeout.current);
    if (mediaRecorder.current) mediaRecorder.current.onstop = null;
    microphone.current?.getTracks().forEach(track => track.stop());
    speechAudio.current?.pause();
  }, []);

  function stopSpeech() {
    if (speechAudio.current) {
      const audio = speechAudio.current;
      speechAudio.current = null;
      audio.pause();
      audio.removeAttribute('src');
      audio.load();
    }
    setSpokenRun(undefined);
    setSpeechLoading(false);
  }

  function speak(run: Run) {
    const wasPlaying = spokenRun === run.run_id;
    stopSpeech();
    if (wasPlaying) return;
    setSpokenRun(run.run_id);
    setSpeechLoading(true);
    const audio = new Audio('/runs/' + encodeURIComponent(run.run_id) + '/speech');
    speechAudio.current = audio;
    const finished = () => {
      if (speechAudio.current === audio) stopSpeech();
    };
    const failed = () => {
      if (speechAudio.current !== audio) return;
      finished();
      setError('Не удалось озвучить ответ.');
    };
    audio.onended = finished;
    audio.onerror = failed;
    audio.onplaying = () => {
      if (speechAudio.current === audio) setSpeechLoading(false);
    };
    void audio.play().catch(failed);
  }

  function merge(next: Run) {
    setRuns(old => old.some(run => run.run_id === next.run_id)
      ? old.map(run => run.run_id === next.run_id && run.version <= next.version ? next : run)
      : [...old, next]);
  }

  async function refresh(id: string) { merge(await api<Run>('/runs/' + id)); }

  async function loadHistory() {
    setHistoryState('loading');
    try {
      const history = await api<Run[]>('/runs');
      setRuns(current => {
        const merged = new Map(history.map(run => [run.run_id, run]));
        for (const run of current) {
          if ((merged.get(run.run_id)?.version ?? -1) <= run.version) merged.set(run.run_id, run);
        }
        return [...merged.values()];
      });
      setHistoryState('ready');
    } catch {
      setHistoryState('error');
    }
  }

  async function loadSession() {
    setError('');
    try {
      const response = await fetch('/session', { credentials: 'same-origin' });
      if (response.status === 401) {
        const details = await response.json().catch(() => ({}));
        setRedirectLogin(details.code === 'OIDC_LOGIN_REQUIRED');
        setNeedsLogin(true);
        return;
      }
      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw new Error(typeof data.detail === 'string' ? data.detail : 'Не удалось открыть сессию.');
      }
      const currentSession = (await response.json()) as Session;
      setNeedsLogin(false);
      setSession(currentSession);
      await loadHistory();
    } catch (e) { setError((e as Error).message); }
  }

  async function login() {
    if (busy || !username.trim() || !password) return;
    setBusy(true); setError('');
    try {
      const currentSession = await api<Session>('/auth/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username: username.trim(), password }),
      });
      setNeedsLogin(false);
      setPassword('');
      setSession(currentSession);
      await loadHistory();
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  }

  useEffect(() => { void loadSession(); }, []);

  const subscriptions = useRef(new Map<string, EventSource>());
  useEffect(() => {
    const open = subscriptions.current;
    const pending = runs.filter(run => pendingStatuses.includes(run.status));
    for (const [id, stream] of open) {
      if (!pending.some(run => run.run_id === id)) { stream.close(); open.delete(id); }
    }
    for (const run of pending) {
      if (open.has(run.run_id)) continue;
      const stream = new EventSource('/runs/' + run.run_id + '/events?after=' + run.version);
      stream.addEventListener('RunUpdated', event => {
        try { merge(JSON.parse(event.data)); } catch { void refresh(run.run_id).catch(() => setOffline(old => [...new Set([...old, run.run_id])])); }
      });
      stream.onerror = () => setOffline(old => old.includes(run.run_id) ? old : [...old, run.run_id]);
      stream.onopen = () => {
        void refresh(run.run_id).then(() => setOffline(old => old.filter(id => id !== run.run_id)))
          .catch(() => setOffline(old => [...new Set([...old, run.run_id])]));
      };
      open.set(run.run_id, stream);
    }
  }, [runs]);
  useEffect(() => () => subscriptions.current.forEach(stream => stream.close()), []);
  useLayoutEffect(() => {
    if (!feed.current || !latestTurn.current) return;
    feed.current.scrollTop += latestTurn.current.getBoundingClientRect().top -
      feed.current.getBoundingClientRect().top - 16;
  }, [latest]);

  function startDialog() {
    if (!latest) return;
    sessionStorage.setItem('bbagent-previous-run', latest);
    setDialogStart(latest);
    setShowHistory(false);
    stopSpeech();
    setDraft('');
    setDocumentReview(undefined);
    setVoiceRetry(undefined);
    setError('');
    retry.current = null;
    composer.current?.focus();
  }

  async function recognize(file: File) {
    if (!session || busy || recording || requestingMicrophone || transcribing || recognizingDocument) return;
    const mx = /\.(?:xml|mx)$/i.test(file.name);
    const maxBytes = mx ? 65_536 : 8 * 1024 * 1024;
    if (file.size > maxBytes) {
      setDocumentReview({ status: 'failed', name: file.name, error: mx ? 'MX-файл превышает лимит 64 КБ.' : 'Файл слишком большой. Максимум 8 МБ.' });
      return;
    }
    setDocumentReview({ status: 'reading', name: file.name });
    setError('');
    const form = new FormData();
    form.append('file', file);
    try {
      const result = await api<RecognizedDocument>('/api/documents/recognize', {
        method: 'POST', headers: { 'X-CSRF-Token': session.csrf }, body: form,
      });
      setDocumentReview({
        status: 'ready', name: file.name, text: result.text, mx: result.mx,
        canUseFields: result.method !== 'mx',
        fields: { recipient: '', amount: '', currency: '', purpose: '', ...result.fields },
      });
    } catch (e) { setDocumentReview({ status: 'failed', name: file.name, error: (e as Error).message }); }
  }

  async function transcribe(blob: Blob) {
    if (!session) return;
    setTranscribing(true); setVoiceStage('uploading'); setError('');
    const form = new FormData();
    form.append('file', blob, 'voice');
    try {
      const response = await fetch('/api/voice/transcribe', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'X-CSRF-Token': session.csrf, Accept: 'application/x-ndjson' }, body: form,
      });
      const text = (await readVoiceResponse(response, setPartialVoice, setVoiceStage)).trim();
      setVoiceRetry(undefined);
      if (text) {
        setDraft(prev => (prev.trim() ? `${prev.trim()} ${text}` : text).slice(0, 4000));
        composer.current?.focus();
      } else {
        setError('Речь не распознана. Говорите ближе к микрофону и попробуйте ещё раз.');
      }
    } catch (e) {
      setVoiceRetry(blob);
      setError((e as Error).message);
    } finally { setTranscribing(false); setPartialVoice(''); }
  }

  async function toggleVoiceRecording() {
    if (!session || busy || transcribing || requestingMicrophone || recognizingDocument) return;
    if (recording && mediaRecorder.current) {
      mediaRecorder.current.stop();
      return;
    }
    if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === 'undefined') {
      setError('Голосовой ввод не поддерживается в этом браузере.');
      return;
    }
    setError('');
    setPartialVoice('');
    stopSpeech();
    setRequestingMicrophone(true);
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      microphone.current = stream;
      const mimeType = ['audio/webm', 'audio/mp4', 'audio/ogg'].find(type => MediaRecorder.isTypeSupported(type));
      const recorder = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream);
      const chunks: Blob[] = [];
      recorder.ondataavailable = event => {
        if (event.data.size > 0) chunks.push(event.data);
      };
      recorder.onstop = () => {
        window.clearTimeout(recordingTimeout.current);
        stream.getTracks().forEach(track => track.stop());
        microphone.current = null;
        mediaRecorder.current = null;
        setRecording(false);
        const blob = new Blob(chunks, { type: recorder.mimeType || chunks[0]?.type || 'audio/webm' });
        if (blob.size === 0) {
          setError('Запись пуста. Попробуйте ещё раз.');
          return;
        }
        void transcribe(blob);
      };
      mediaRecorder.current = recorder;
      recorder.start();
      recordingTimeout.current = window.setTimeout(() => {
        if (recorder.state === 'recording') recorder.stop();
      }, 59_000);
      setRecording(true);
    } catch {
      microphone.current?.getTracks().forEach(track => track.stop());
      microphone.current = null;
      mediaRecorder.current = null;
      setError('Не удалось получить доступ к микрофону.');
    } finally {
      setRequestingMicrophone(false);
    }
  }

  async function send(message: string, parent?: string, choiceId?: string) {
    if (!session || busy || recording || requestingMicrophone || transcribing || recognizingDocument || !message.trim()) return;
    const independentRequest = prompts.some(prompt => prompt.message === message) ||
      /^(?:сколько денег|(?:проверь|покажи) баланс|найди (?:операцию|платёж|последн)|хватит ли денег|спиши|списать|удали|заплати|оплати|переведи|(?:нужно|надо|хочу) перевести|повтори (?:последний )?плат[её]ж (?:ООО|ИП|ЗАО|ОАО|ЧУП|УП|за))/iu.test(message.trim());
    const lastRun = runs.at(-1);
    const explanation = /^\s*(?:почему|объясни|поясни)/iu;
    const lastRequest = runs.slice(firstInDialog).reverse().find(run => !explanation.test(run.message ?? ''));
    const continuation = parent ?? (independentRequest ? undefined
      : lastRun?.message && explanation.test(lastRun.message) && !explanation.test(message)
        ? lastRequest?.run_id ?? latest
        : latest);
    if (!retry.current || retry.current.message !== message || retry.current.continuation !== continuation) {
      retry.current = { message, continuation, key: crypto.randomUUID() };
    }
    setBusy(true); setError('');
    try {
      const result = await mutate<{ run_id: string }>(session, '/chat', {
        message, continuation_id: continuation, ...(choiceId ? { choice_id: choiceId } : {}),
      }, 'POST', { 'Idempotency-Key': retry.current.key });
      animatedRuns.current.add(result.run_id);
      await refresh(result.run_id); retry.current = null; setDraft('');
    } catch (e) { setError((e as Error).message); setDraft(message); }
    finally { setBusy(false); }
  }

  if (!session) {
    return <main className="session-screen">
      {needsLogin && redirectLogin ? <section className="login-box" aria-labelledby="login-title">
        <h1 id="login-title">Вход в бизнес-банк</h1>
        <button type="button" className="confirm" onClick={() => window.location.assign('/auth/start')}>Войти через банк</button>
      </section> : needsLogin ? <form className="login-box" aria-labelledby="login-title" onSubmit={event => { event.preventDefault(); void login(); }}>
        <h1 id="login-title">Вход в бизнес-банк</h1>
        <label>Логин<input value={username} readOnly={busy} onChange={event => { setUsername(event.target.value); setError(''); }} autoComplete="username" /></label>
        <label>Пароль<input type="password" value={password} readOnly={busy} onChange={event => { setPassword(event.target.value); setError(''); }} autoComplete="current-password" /></label>
        {error && <p className="error" role="alert">{error}</p>}
        <button type="submit" className="confirm" disabled={busy || !username.trim() || !password}>{busy ? 'Входим…' : 'Войти'}</button>
      </form> : error ? <div className="login-box">
        <p className="error" role="alert">{error}</p>
        <button className="text-button" onClick={() => void loadSession()}>Повторить загрузку</button>
      </div> : <p role="status">Проверяем сессию…</p>}
    </main>;
  }

  const latestBalance = [...runs].reverse().find(run => run.balance)?.balance ?? session.balance;
  return <div className="layout">
    <header className="app-bar">
      <div>
        <h1>Банковский помощник</h1>
        {session.demo && <span className="hint">Демо-режим</span>}
      </div>
      {latestBalance != null && <div className="account" aria-live="polite">
        <span className="hint">Расчётный счёт</span>
        <strong>{money(latestBalance)}</strong>
      </div>}
    </header>
    <main className="workspace">
      <aside className="sidebar" aria-labelledby="quick-requests">
        <h2 id="quick-requests">Быстрые запросы</h2>
        <div className="prompts">{prompts.map(({ icon, label, message }) =>
          <button className="prompt" disabled={busy} key={label} onClick={() => void send(message)}>
            <Icon name={icon} /><span>{label}</span>
          </button>)}</div>
      </aside>
      {!!runs.length && <div className="conversation-actions">
        <button className="text-button" disabled={!latest || busy || recording || requestingMicrophone || transcribing || recognizingDocument} onClick={startDialog}>Новый диалог</button>
        {!!firstInDialog && <button className="text-button" aria-expanded={showHistory} aria-controls="conversation" onClick={() => setShowHistory(value => !value)}>
          {showHistory ? 'Скрыть историю' : 'Показать историю'}
        </button>}
      </div>}
      <section id="conversation" className="feed" ref={feed} aria-label="Переписка" tabIndex={0}>
        {historyState === 'error' && <div role="alert">Не удалось загрузить историю диалога. <button className="text-button" onClick={() => void loadHistory()}>Повторить загрузку</button></div>}
        {historyState === 'loading' && <p role="status">Загружаем историю…</p>}
        {historyState === 'ready' && !visibleRuns.length && <div className="welcome"><p>Запросы и результаты появятся здесь.</p></div>}
        {visibleRuns.map(run => <article key={run.run_id} className="turn" ref={run.run_id === latest ? latestTurn : null}>
          {run.message && <p className="user-message">{run.message}</p>}
          {!!run.plan?.length && <ol className="run-plan" aria-label="План запроса">
            {run.plan.map(step => <li key={step.id} data-status={step.status}>
              <span>{step.label}</span><small>{planStatusLabels[step.status]}</small>
            </li>)}
          </ol>}
          <div className="answer">
            {!run.payment && <p className="run-status" role="status"><span className="status">{run.status === 'working' && run.activity
              ? activityLabels[run.activity] : runLabels[run.status] ?? 'Статус уточняется'}</span></p>}
            {run.status !== 'working' && (!run.payment || run.answer !== run.bank_status) &&
              <ProgressiveAnswer key={run.answer} text={run.answer}
                animate={animatedRuns.current.has(run.run_id) && !run.payment && !run.forecast}
                onComplete={() => animatedRuns.current.delete(run.run_id)} />}
            {!pendingStatuses.includes(run.status) && <button type="button" className="text-button listen"
              onClick={() => speak(run)} disabled={recording || requestingMicrophone} aria-pressed={spokenRun === run.run_id}>
              {spokenRun === run.run_id ? 'Остановить озвучивание' : 'Прослушать ответ'}
            </button>}
            {spokenRun === run.run_id && speechLoading && <p className="hint" role="status">Готовим озвучивание…</p>}
            {!run.payment && !run.forecast && run.bank_result?.operation === 'Balance' && <BalanceSummary bank={run.bank_result} />}
            {!run.payment && run.next_step && run.next_step !== run.answer && <p className="hint">{run.next_step}</p>}
            {offline.includes(run.run_id) && pendingStatuses.includes(run.status) && <small role="status">Восстанавливаем соединение…</small>}
            {!!run.choices?.length && <div className="choices" role="group" aria-label="Варианты выбора">{run.choices.map((choice, idx) =>
              <button className="plain choice" disabled={busy} key={choice.id ?? choice.label ?? idx} onClick={() => void send(choice.message ?? choice.label, run.run_id, choice.id)}>
                <span>{choice.label}</span>
                {choice.id && !choice.label.includes(choice.id) && <code className="choice-id">{choice.id}</code>}
              </button>)}</div>}
            {run.sources?.map((source, idx) => <details className="source" key={source.id ?? idx}>
              <summary>
                {source.label ?? `${source.type === 'document' || !source.type ? 'Документ' : source.type} ${source.id}`}
                {source.date ? ` · ${source.date}` : ''}
              </summary>
              {(source.recipient || source.amount != null) && <p>
                {source.recipient ?? ''}{source.recipient && source.amount != null ? ' · ' : ''}
                {source.amount != null ? money(source.amount, source.currency ?? 'BYN') : ''}
              </p>}
              {source.purpose && <p>{source.purpose}</p>}
              {source.type === 'transaction' && <button type="button" className="plain" disabled={busy}
                onClick={() => void send(`Объясни операцию ${source.id}`, run.run_id)}>Объяснить операцию</button>}
              {source.type === 'rule' && (source.version || source.source_ref) && <p className="hint">
                {[source.version && `${source.id} · версия ${source.version}`, source.source_ref].filter(Boolean).join(' · ')}
              </p>}
              {(source.operation || source.step_id) && <p className="hint">
                {source.operation && <span>Операция: {source.operation} </span>}
                {source.step_id && <button type="button" className="text-button source-link" onClick={() => {
                  const traceDetails = document.getElementById('trace-' + run.run_id) as HTMLDetailsElement | null;
                  if (traceDetails) traceDetails.open = true;
                  document.getElementById(`step-${run.run_id}-${source.step_id}`)?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
                }}>Показать шаг</button>}
              </p>}
            </details>)}
            {run.forecast && <section className="payment forecast" aria-label="Прогноз остатка">
              <div className="cardhead"><strong>Прогноз остатка</strong><span className="hint">{run.forecast.horizon}</span></div>
              {(run.forecast.balance_date || run.forecast.target_date) && <p className="hint">
                {run.forecast.balance_date && <>Дата банковского снимка: {run.forecast.balance_date}</>}
                {run.forecast.balance_date && run.forecast.target_date && ' · '}
                {run.forecast.target_date && <>Горизонт до {run.forecast.target_date}</>}
              </p>}
              <div className="money-summary forecast-summary">
                <div><span>Плановые списания</span><strong>{money(run.forecast.outgoing, run.forecast.currency)}</strong></div>
                <div><span>Прогноз остатка</span><strong>{money(run.forecast.expected, run.forecast.currency)}</strong></div>
                {run.forecast.shortfall_amount && !/^0(?:\.0+)?$/.test(run.forecast.shortfall_amount) &&
                  <div><span>Не хватает</span><strong>{money(run.forecast.shortfall_amount, run.forecast.currency)}</strong></div>}
              </div>
              <dl>
                {([['Текущий остаток', run.forecast.balance], ['Поступления', run.forecast.incoming]]).map(([label, value]) =>
                  <React.Fragment key={label}><dt>{label}</dt><dd>{money(value, run.forecast!.currency)}</dd></React.Fragment>)}
              </dl>
              {run.forecast.assumptions?.map(item => <p key={item}><b>Допущение.</b> {item}</p>)}
              {run.forecast.gaps?.map(item => <p key={item}><b>Не хватает данных.</b> {item}</p>)}
              {!!run.forecast.sources?.length && <p className="hint">Расчёт использует банковский остаток и известные будущие операции. Источники показаны выше.</p>}
            </section>}
            {run.payment && <PaymentCard key={run.payment.id + ':' + run.payment.version} run={run} payment={run.payment} session={session} refresh={() => refresh(run.run_id)} />}
            {(!!run.trace?.length || !!run.stages?.length || (run.trace_id && ['working', 'submitting'].includes(run.status))) && <div className="explain">
              <details id={'trace-' + run.run_id} open={['working', 'submitting'].includes(run.status)}>
                <summary>Шаги запроса{turnSteps(run).length ? ` (${turnSteps(run).length})` : ''}</summary>
                {!!run.stages?.length && <ol className="run-stages" aria-label="Статусы запроса">{run.stages.map((stage, index) =>
                  <li key={index}><strong>{stageLabels[stage.code] ?? stage.code}</strong>
                    {stage.at && <time dateTime={stage.at}>{formatTimestamp(stage.at)}</time>}</li>)}</ol>}
                {!!run.trace?.length && <ol>{turnSteps(run).map((step, index, steps) => <li key={index} id={step.step_id && steps.findIndex(candidate => candidate.step_id === step.step_id) === index ? `step-${run.run_id}-${step.step_id}` : undefined}>
                  <strong>{traceLabels[step.operation] ?? step.operation}</strong>
                  {step.purpose && <span className="hint">{step.purpose}</span>}
                  <span>{step.outcome?.startsWith("Шаг ") && traceLabels[step.operation] ? "" : step.outcome}</span>
                  {step.arguments && <code className="trace-arguments">{compactArguments(step.arguments)}</code>}
                  {!!step.rule_ids?.length && <span className="hint">Правила: {step.rule_ids.join(', ')}</span>}
                  {(step.actor || step.duration_ms != null) && <small className="hint">
                    {[step.actor && `Участник: ${auditActorLabels[step.actor] ?? step.actor}`,
                      step.duration_ms != null && `Длительность: ${step.duration_ms} мс`].filter(Boolean).join(' · ')}
                  </small>}
                  {step.at && <time dateTime={step.at}>{formatTimestamp(step.at)}</time>}
                </li>)}</ol>}
                <small>ID трассировки <code>{run.trace_id}</code></small>
              </details>
              {!!run.audit?.length && <details className="mx-details audit">
                <summary>Аудит операции ({run.audit.length})</summary>
                <ol>{run.audit.map((entry, index) => <li key={index}>
                  <strong>{auditActorLabels[entry.actor ?? ''] ?? entry.actor ?? 'Система'}</strong>
                  <span> · {entry.action}</span>
                  {entry.at && <time dateTime={entry.at}> · {formatTimestamp(entry.at)}</time>}
                  {!!entry.rule_ids?.length && <span className="hint"> · правила {entry.rule_ids.join(', ')}</span>}
                  {entry.details && Object.keys(entry.details).length > 0 && <code className="trace-arguments">{compactArguments(entry.details)}</code>}
                </li>)}</ol>
              </details>}
              <button className="plain" disabled={busy} onClick={() => void send('Почему ты так решил?', run.run_id)}>Почему?</button>
            </div>}
          </div>
        </article>)}
      </section>
      <footer>
        {error && <p className="error" role="alert">{error}</p>}
        {voiceRetry && !transcribing && <div className="upload-actions">
          <button type="button" className="plain" disabled={busy || recording || recognizingDocument} onClick={() => void transcribe(voiceRetry)}>Повторить распознавание записи</button>
          <button type="button" className="text-button" onClick={() => { setVoiceRetry(undefined); setError(''); }}>Удалить запись</button>
        </div>}
        {documentReview && <section className="document-review" aria-label="Распознанный документ" data-status={documentReview.status}>
          <div className="document-heading">
            <strong>{documentReview.name}</strong>
            <span className="status" role="status">{{
              reading: 'Читаем файл…', failed: 'Файл не прочитан',
              ready: documentReview.status === 'ready' && documentReview.mx
                ? (documentReview.mx.warnings?.length ? 'MX требует сверки' : 'MX проверен по схеме') : 'Готов к проверке реквизитов',
              inserted: 'Реквизиты в сообщении',
            }[documentReview.status]}</span>
            {documentReview.status !== 'reading' && <button type="button" className="text-button" onClick={() => setDocumentReview(undefined)}>Убрать файл</button>}
          </div>
          {documentReview.status === 'failed' && <p className="error" role="alert">{documentReview.error}</p>}
          {documentReview.status === 'ready' && <>
          {documentReview.mx && <MxReport mx={documentReview.mx} />}
          {documentReview.canUseFields && <>
          <p className="hint">Проверьте распознанные реквизиты. Пустые поля можно заполнить вручную.</p>
          <div className="document-fields">
            {([['recipient', 'Получатель'], ['amount', 'Сумма'], ['currency', 'Валюта'], ['purpose', 'Назначение']] as const).map(([field, label]) =>
              <label key={field}>{label}<input value={documentReview.fields[field]} maxLength={field === 'purpose' ? 210 : field === 'currency' ? 3 : field === 'recipient' ? 120 : 26} onChange={event => {
                const value = event.target.value;
                setDocumentReview(current => current?.status === 'ready' ? { ...current, fields: { ...current.fields, [field]: value } } : current);
              }} /></label>)}
          </div>
          <button type="button" className="plain" disabled={!documentReview.fields.recipient.trim()} onClick={() => {
            const { recipient, amount, currency, purpose } = documentReview.fields;
            const fields = [`Получатель: ${recipient.trim()}`, amount.trim() && `Сумма: ${amount.trim()}`, currency.trim() && `Валюта: ${currency.trim().toUpperCase()}`, purpose.trim() && `Назначение: ${purpose.trim()}`];
            setDraft(fields.filter(Boolean).join('\n'));
            setDocumentReview({ status: 'inserted', name: documentReview.name });
            composer.current?.focus();
          }}>{draft.trim() ? "Заменить сообщение реквизитами" : "Вставить реквизиты в сообщение"}</button>
          </>}
          <details><summary>{documentReview.mx ? 'Исходный XML' : 'Распознанный текст'}</summary><pre>{documentReview.text}</pre></details>
          </>}
        </section>}
        {(busy || transcribing || recording || requestingMicrophone) && <p className="hint" role="status">
          {requestingMicrophone ? 'Ожидаем доступ к микрофону…' : recording ? 'Идёт запись голоса…' : transcribing ? voiceStages[voiceStage] : 'Отправляем запрос…'}
        </p>}
        {partialVoice && <p className="voice-preview">{partialVoice}</p>}
        <form className="composer" onSubmit={event => { event.preventDefault(); void send(draft.trim()); }}>
          <input ref={fileInput} type="file" accept=".mx,.xml,.pdf,.docx,.txt,.png,.jpg,.jpeg" hidden onChange={event => {
            const file = event.currentTarget.files?.[0];
            event.currentTarget.value = '';
            if (file) void recognize(file);
          }} />
          <button type="button" className="mic-button" aria-label="Прикрепить документ" title="MX/XML до 64 КБ, PDF, DOCX, TXT, PNG или JPEG до 8 МБ"
            disabled={busy || recording || transcribing || requestingMicrophone || recognizingDocument}
            onClick={() => fileInput.current?.click()}><Icon name="attach" /></button>
          <textarea ref={composer} aria-label="Сообщение" maxLength={4000} rows={1} placeholder="Напишите банковский запрос" value={draft} onChange={event => setDraft(event.target.value)} onKeyDown={event => {
            if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); void send(draft.trim()); }
          }} />
          <button
            type="button"
            className={recording ? 'mic-button recording' : 'mic-button'}
            disabled={busy || transcribing || requestingMicrophone || recognizingDocument}
            aria-label={recording ? 'Остановить запись' : 'Голосовой ввод'}
            onClick={() => void toggleVoiceRecording()}
          ><Icon name={recording ? 'stop' : 'mic'} /></button>
          <button type="submit" disabled={busy || recording || requestingMicrophone || transcribing || recognizingDocument || !draft.trim()} aria-label="Отправить"><Icon name="send" /></button>
        </form>
      </footer>
    </main>
  </div>;
}

createRoot(document.getElementById('root')!).render(<App />);

