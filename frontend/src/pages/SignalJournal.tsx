import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { api } from '@/api/client';
import { useLocale, useT } from '@/i18n';
import '@/styles/signal-journal.css';

const copy = {
  ru: { week: 'Неделя', month: 'Месяц', all: 'Все', entry: 'Вход', reentry: 'Реентри', addon: 'Доливка',
    filled: 'Исполнен', manual: 'Ручная позиция', pending: 'Ордер ожидает', error: 'Ошибка', skipped: 'Пропущен', unconfirmed: 'Без подтверждения', simulated: 'В симуляции',
    net: 'Чистый итог', average: 'На закрытую сделку', drawdown: 'Просадка по снимкам', closed: 'Закрыто сделок',
    posted: 'Пост в канале', receipt: 'Получен', decision: 'Разбор завершён', checked: 'Результат попытки входа', fill: 'Вход в MT5',
    compare: 'Сравнить стопы', quote: 'Первая котировка после получения', paper: 'Виртуальный вход', stop: 'Стоп сработал',
    take: 'TP1 задет раньше стопа', notHit: 'Порог не задет', tp: 'Касание TP1', noEntry: 'За первые 5 минут подходящей цены входа не было.',
    noQuotes: 'Котировки недоступны.', unavailable: 'Разбор сейчас недоступен. Попробуй позже.',
    horizon: 'Первые 4 часа после получения сигнала. Вход в зоне проверяется первые 5 минут.',
    empty: 'Сигналов за этот период нет.', more: 'Показать ещё', limited: 'Журнал охватывает последние 2 000 редакций постов.',
    coverage: 'Снимки с', edits: 'Редакции', started: 'Начало обработки' },
  en: { week: 'Week', month: 'Month', all: 'All', entry: 'Entry', reentry: 'Re-entry', addon: 'Add-on',
    filled: 'Filled', manual: 'Manual position', pending: 'Order pending', error: 'Error', skipped: 'Skipped', unconfirmed: 'Unconfirmed', simulated: 'Simulated',
    net: 'Net P&L', average: 'Per closed trade', drawdown: 'Sampled drawdown', closed: 'Closed trades',
    posted: 'Posted', receipt: 'Received', decision: 'Review finished', checked: 'Entry attempt result', fill: 'MT5 fill',
    compare: 'Compare stops', quote: 'First quote after receipt', paper: 'Simulated entry', stop: 'Stop hit',
    take: 'TP1 hit before stop', notHit: 'Level untouched', tp: 'TP1 touch', noEntry: 'No eligible entry price in the first 5 minutes.',
    noQuotes: 'Quote history is unavailable.', unavailable: 'Replay is unavailable. Try again later.',
    horizon: 'First 4 hours after receipt. Entry zone checked for the first 5 minutes.',
    empty: 'No signals for this period.', more: 'Show more', limited: 'The journal covers the latest 2,000 post revisions.',
    coverage: 'Samples from', edits: 'Revisions', started: 'Processing started' },
  uz: { week: 'Hafta', month: 'Oy', all: 'Hammasi', entry: 'Kirish', reentry: 'Qayta kirish', addon: 'Qo‘shimcha kirish',
    filled: 'Bajarildi', manual: 'Qo‘lda ochilgan', pending: 'Buyurtma kutilmoqda', error: 'Xato', skipped: 'O‘tkazildi', unconfirmed: 'Tasdiqlanmagan', simulated: 'Simulyatsiyada',
    net: 'Sof natija', average: 'Yopilgan bitimga', drawdown: 'Qaydlar bo‘yicha pasayish', closed: 'Yopilgan bitimlar',
    posted: 'Kanalda e’lon qilindi', receipt: 'Qabul qilindi', decision: 'Tahlil tugadi', checked: 'Kirish urinishi natijasi', fill: 'MT5 kirishi',
    compare: 'Stoplarni solishtirish', quote: 'Qabul qilingandan keyingi ilk kotirovka', paper: 'Simulyatsiya kirishi', stop: 'Stop ishladi',
    take: 'Avval TP1 ga yetdi', notHit: 'Darajaga yetmadi', tp: 'TP1 ga yetdi', noEntry: 'Dastlabki 5 daqiqada mos kirish narxi topilmadi.',
    noQuotes: 'Kotirovkalar mavjud emas.', unavailable: 'Tahlil mavjud emas. Keyinroq urinib ko‘ring.',
    horizon: 'Qabuldan keyingi ilk 4 soat. Kirish hududi ilk 5 daqiqada tekshiriladi.',
    empty: 'Ushbu davrda signal yo‘q.', more: 'Yana ko‘rsatish', limited: 'So‘nggi 2 000 ta post tahriri hisobga olingan.',
    coverage: 'Qaydlar boshi', edits: 'Tahrirlar', started: 'Ishlov boshlandi' },
};

type Labels = typeof copy.en;
type Period = 'week' | 'month';
type Kind = 'entry' | 'reentry' | 'addon';
type Row = { id: number; source: string; kind: Kind; text: string; revisions: number; reason: string | null;
  status: 'filled' | 'manual' | 'pending' | 'error' | 'skipped' | 'unconfirmed' | 'simulated'; posted_at: number; received_at: number;
  started_at: number | null; decision_at: number | null; entry_checked_at: number | null; filled_at: number | null;
  fill_price: number | null; replay: boolean; changes: { at: number; number: number; reason: string | null }[] };
type Snapshot = { rows: Row[]; currency: string; net: number; closed: number; average: number | null;
  drawdown: number | null; sampled_from: number | null; truncated: boolean };
type Touch = { at: number; price: number };
type Replay = { status: 'checked' | 'no_entry' | 'no_quotes' | 'unavailable' | 'unsupported';
  quote?: { at: number; bid: number; ask: number } | null; entry?: (Touch & { side: string }) | null;
  stops?: { '75': Touch | null; '150': Touch | null }; tp?: Touch | null };

function SignalReplay({ id, labels, time, price }: { id: number; labels: Labels; time: (at: number) => string; price: Intl.NumberFormat }) {
  const t = useT();
  const [data, setData] = useState<Replay>();
  const [loading, setLoading] = useState(false);
  async function load() {
    setLoading(true);
    try { setData(await api.get<Replay>(`/history/signals/${id}/replay`)); }
    catch { setData({status: 'unavailable'}); }
    finally { setLoading(false); }
  }
  const showTouch = (hit: Touch, withElapsed = false) => {
    const seconds = data?.entry ? Math.max(0, Math.round(hit.at - data.entry.at)) : 0;
    const elapsed = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
    return `${price.format(hit.price)} · ${time(hit.at)}${withElapsed ? ` · +${elapsed}` : ''}`;
  };
  return <section className="signal-journal__replay">
    <button className="btn btn--sm" type="button" onClick={() => void load()} disabled={loading}>
      {loading ? t('app.loading') : labels.compare}
    </button>
    {data && <div aria-live="polite">
      {data.quote && <p>{labels.quote} · Bid {price.format(data.quote.bid)} / Ask {price.format(data.quote.ask)} · {time(data.quote.at)}</p>}
      {data.status === 'no_entry' && <p>{labels.noEntry}</p>}
      {data.status === 'no_quotes' && <p>{labels.noQuotes}</p>}
      {(data.status === 'unavailable' || data.status === 'unsupported') && <p>{labels.unavailable}</p>}
      {data.entry && data.stops && <>
        <p>{labels.paper} · {data.entry.side.toUpperCase()} {showTouch(data.entry)}</p>
        <dl className="signal-journal__facts">
          {([75, 150] as const).map(distance => {
            const hit = data.stops?.[distance];
            return <div key={distance}><dt>SL {distance} pips</dt>
              <dd>{hit ? `${labels.stop} · ${showTouch(hit, true)}` : data.tp ? labels.take : labels.notHit}</dd></div>;
          })}
          <div><dt>{labels.tp}</dt><dd>{data.tp ? showTouch(data.tp, true) : labels.notHit}</dd></div>
        </dl>
        <p>{labels.horizon}</p>
      </>}
    </div>}
  </section>;
}

export default function SignalJournal() {
  const { locale } = useLocale();
  const t = useT();
  const labels = copy[locale];
  const [period, setPeriod] = useState<Period>('week');
  const [kind, setKind] = useState<Kind | 'all'>('all');
  const [limit, setLimit] = useState(30);
  const [snapshot, setSnapshot] = useState<Snapshot>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const request = new AbortController();
    setSnapshot(undefined);
    setFailed(false);
    api.get<Snapshot>(`/history/signals?period=${period}`, {signal: request.signal})
      .then(data => { if (!request.signal.aborted) setSnapshot(data); })
      .catch(() => { if (!request.signal.aborted) setFailed(true); });
    return () => request.abort();
  }, [period]);
  const rows = snapshot?.rows.filter(row => kind === 'all' || row.kind === kind) ?? [];
  const clock = new Intl.DateTimeFormat(locale, { timeZone:'Asia/Tashkent', dateStyle:'short', timeStyle:'medium' });
  const price = new Intl.NumberFormat(locale, { maximumFractionDigits: 3 });
  const currency = new Intl.NumberFormat(locale, { style:'currency', currency:snapshot?.currency ?? 'USD' });
  const time = (at: number) => clock.format(at * 1000);
  const money = (amount: number | null) => amount === null ? '—' : currency.format(amount);
  return <div className="page stack signal-journal">
    <header className="row row--wrap"><Link to="/history" className="btn btn--sm">{t('nav.history')}</Link>
      <h1>{t('history.signals')}</h1></header>
    <div className="row row--wrap" role="group" aria-label={`${labels.week} / ${labels.month}`}>
      {(['week','month'] as const).map(item => <button className="btn btn--sm" key={item} type="button"
        aria-pressed={period === item} onClick={() => { setLimit(30); setPeriod(item); }}>{labels[item]}</button>)}
    </div>
    {!snapshot ? <p role="status">{failed ? labels.unavailable : t('app.loading')}</p> : <>
      <dl className="signal-journal__metrics card">
        <div><dt>{labels.net}</dt><dd>{money(snapshot.net)}</dd></div>
        <div><dt>{labels.average}</dt><dd>{money(snapshot.average)}</dd></div>
        <div><dt>{labels.drawdown}</dt><dd>{money(snapshot.drawdown)}</dd>
          {snapshot.sampled_from && <small>{labels.coverage} {time(snapshot.sampled_from)}</small>}</div>
        <div><dt>{labels.closed}</dt><dd>{snapshot.closed}</dd></div>
      </dl>
      <div className="row row--wrap" role="group" aria-label={t('history.signals')}>
        {(['all','entry','reentry','addon'] as const).map(item => <button className="btn btn--sm" key={item} type="button"
          aria-pressed={kind === item} onClick={() => { setLimit(30); setKind(item); }}>{labels[item]}</button>)}
      </div>
      {snapshot.truncated && <p>{labels.limited}</p>}
      {!rows.length && <p>{labels.empty}</p>}
      {rows.slice(0,limit).map(row => <details className="card signal-journal__row" key={row.id}>
        <summary><strong>{labels[row.kind]} · {row.source}</strong><span>{labels[row.status]} · {time(row.received_at)}</span></summary>
        <p className="signal-journal__post">{row.text}</p>
        <dl className="signal-journal__facts">
          <div><dt>{labels.posted}</dt><dd>{time(row.posted_at)}</dd></div>
          <div><dt>{labels.receipt}</dt><dd>{time(row.received_at)}</dd></div>
          {row.started_at && <div><dt>{labels.started}</dt><dd>{time(row.started_at)}</dd></div>}
          {row.filled_at && <div><dt>{labels.fill}</dt><dd>{time(row.filled_at)} · {row.fill_price === null ? '—' : price.format(row.fill_price)}</dd></div>}
          {row.entry_checked_at && <div><dt>{labels.checked}</dt><dd>{time(row.entry_checked_at)}</dd></div>}
          {row.decision_at && <div><dt>{labels.decision}</dt><dd>{time(row.decision_at)}</dd></div>}
        </dl>
        {row.reason && <p>{row.reason}</p>}
        {row.revisions > 1 && <details><summary>{labels.edits} · {row.revisions}</summary>
          <ul>{row.changes.map(change => <li key={change.number}>#{change.number} · {time(change.at)}
            {change.reason && ` · ${change.reason}`}</li>)}</ul></details>}
        {row.replay && <SignalReplay id={row.id} labels={labels} price={price} time={time} />}
      </details>)}
      {rows.length > limit && <button type="button" className="btn btn--sm" onClick={() => setLimit(limit + 30)}>{labels.more}</button>}
    </>}
  </div>;
}
