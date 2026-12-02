import type { CSSProperties } from 'react';
import { lazy, Suspense, useEffect, useRef, useState } from 'react';
import type { Locale } from '@/i18n';
import type { ComparisonTrade } from './PerformanceCandles';
import '@/styles/performance.css';

const PerformanceCandles = lazy(() => import('./PerformanceCandles'));

type ReviewPoint = { at: number; price: number; gross: number; cause: string };
type ExitReview = {
  side: string; entry: number; exit: number; closed_at: number; actual_net: number | null;
  fixed: ReviewPoint | null; channel: ReviewPoint | null; best: ReviewPoint | null; worst: ReviewPoint | null; last: ReviewPoint | null;
  targets: { number: number; price: number; result: ReviewPoint | null }[];
  milestones: { at: number; pips: number | null; target: number | null; observed_pips: number | null }[];
  unread_voice: number;
};
type Tp75Order = Omit<ComparisonTrade, 'side' | 'entry' | 'opened_at' | 'result'> & {
  lots: number; initial_sl: number; entry?: number; opened_at?: number | null; cancelled_at?: number;
  result: (NonNullable<ComparisonTrade['result']> & { net: number; fee: number; level: number | null }) | null;
};
type Tp75Signal = {
  kind?: 'entry' | 'addon'; side: string; entry: number; opened_at: number; orders: Tp75Order[];
  stop_moves: { at: number; price: number; cause: string }[];
};
type Tp75Day = {
  opening: number; balance: number; target: number | null; net: number; reached: boolean;
  signals: Tp75Signal[]; addons_net?: number;
  counts?: { opened: number; open: number; closed: number; wins: number; losses: number; stops: number };
};
type PaperScenario = 'tp75' | 'tp75_addons' | 'tp200';
type Scenario = 'actual' | 'comparison' | PaperScenario;
type Day = {
  date: string; net: number; positions: number; wins: number; losses: number;
  stops: number; opened: number; unknown: number; state: string; level?: number; weekend: boolean;
  goal_reached?: boolean;
  simulation?: { gross: number; closed: number; open: number };
  reviews?: ExitReview[];
  comparison?: { target: number; opened: ComparisonTrade[]; reached: boolean; pip: number };
  tp75?: Tp75Day;
  tp75_addons?: Tp75Day;
  tp200?: Tp75Day;
};
type Period = {
  start: string; end: string; net: number; active_days: number; win_days: number;
  loss_days: number; unknown: number; days: Day[];
};
type Snapshot = { today: string; currency: string; timezone: string; tp75_start?: string | null; tp75_addons_start?: string | null;
  tp200_start?: string; tp200_through?: string | null; tp200_history?: Period; week: Period; month: Period };

const copy = {
  ru: {
    title: 'Статистика торговли', week: 'Неделя', month: 'Месяц', net: 'Чистый результат',
    days: 'Торговых дней', wins: 'Дней в плюс', losses: 'Дней в минус', positions: 'Закрыто позиций',
    positive: 'Прибыльных', negative: 'Убыточных', stops: 'По стопу', loading: 'Загружаем статистику…',
    unavailable: 'Статистика пока недоступна', noTrades: 'Нет закрытых позиций', future: 'День ещё не наступил',
    untracked: 'Вне периода учёта', unknown: 'Часть результатов ещё не подтверждена', all: 'Все',
    fullMonth: 'Весь месяц', weekend: 'Выходной', flat: 'Нулевой итог',
    opened: 'Открыто позиций', entryOnly: 'Были входы, закрытий не было',
    dayNote: 'Заметка дня', goalReached: 'Дневная цель достигнута.', dayWin: 'По закрытым позициям день в плюсе.',
    dayLoss: 'По закрытым позициям день в минусе.', simulationNet: 'После цели в симуляции {amount} до издержек.',
    simulationOpen: 'Позиций ещё открыто в симуляции — {count}.',
    review: 'После выхода', fixed: 'С исходными SL и TP', channel: 'По текстовым командам канала',
    best: 'Лучшее движение после выхода', worst: 'Худшее движение после выхода', actual: 'Фактический выход',
    gross: 'Оценка от цены входа до издержек', unhit: 'Уровень пока не сработал', mark: 'Оценка по последней котировке',
    close: 'Закрытие по команде', progress: 'Канал сообщил', observed: 'От нашего входа на момент получения',
    voice: 'Есть голосовые сообщения без расшифровки. В расчёт вошли текстовые команды.',
    actualTab: '0,01 · Факт', comparisonTab: '0,02 · Симуляция', comparisonLevels: 'Дневная цель 20% · SL 75 пипсов',
    comparisonGross: 'Оценка до издержек', comparisonBest: 'Максимум в плюс до выхода', noQuotes: 'Пока нет котировок',
    elapsed: 'Через {time} после входа', minute: 'мин', second: 'сек',
    noComparison: 'За этот день пока нет расчётов.', noOutcome: 'SL или TP ещё не сработал',
    dayTarget: 'Цель дня', candleChart: 'График сделки', enter: 'Вход', exit: 'Выход',
    scenario: 'Режим статистики', tp75Tab: '$1 000 · TP75 без доливок', tp75AddonsTab: '$1 000 · TP75 с доливками',
    addon: 'Доливка', addonsResult: 'Результат доливок',
    tp75Levels: 'Цель 10% · Лот и TP1 по остатку · SL 50 пипсов',
    tp200Tab: 'TP200 · 2 × 0,10', tp200Levels: 'TP1 200 · SL 100 пипсов · Трейлинг', historyDays: '14 дней',
    channelClose: 'Закрытие по команде канала',
    openingBalance: 'На начало дня', paperBalance: 'Текущий баланс', order: 'Ордер', lot: 'лот',
    initialStop: 'Начальный SL', activeStop: 'Текущий SL', stopHistory: 'Переносы стопа',
    pendingLimit: 'Лимитка ждёт входа', cancelledLimit: 'Лимитка отменена',
    fees: 'Комиссия', exitLevel: 'Уровень',
    paperGoal: 'Закрытая прибыль достигла дневной цели. Новые входы завтра.',
    paperPaused: 'Симуляция начнётся с первого сигнала.', firstTracked: 'Начало симуляции',
    moveBreakEven: 'Безубыток', moveTrailing: 'Трейлинг', moveGoal: 'Стоп у дневной цели', dayEnd: 'Конец дня',
    zoomIn: 'Приблизить', zoomOut: 'Отдалить', resetChart: 'Сбросить масштаб',
  },
  en: {
    title: 'Trading performance', week: 'Week', month: 'Month', net: 'Net result',
    days: 'Trading days', wins: 'Positive days', losses: 'Negative days', positions: 'Closed positions',
    positive: 'Profitable', negative: 'Unprofitable', stops: 'Stopped out', loading: 'Loading performance…',
    unavailable: 'Performance is unavailable', noTrades: 'No closed positions', future: 'Upcoming day',
    untracked: 'Outside tracking period', unknown: 'Some results are unconfirmed', all: 'All',
    fullMonth: 'Full month', weekend: 'Weekend', flat: 'Flat',
    opened: 'Opened positions', entryOnly: 'Entries without a close',
    dayNote: 'Day note', goalReached: 'The daily goal was reached.', dayWin: 'Closed positions ended in profit.',
    dayLoss: 'Closed positions ended in loss.', simulationNet: 'Post-goal simulation returned {amount} before costs.',
    simulationOpen: '{count} positions still open in simulation.',
    review: 'After exit', fixed: 'With the original SL and TP', channel: 'Following written channel instructions',
    best: 'Best price move after exit', worst: 'Worst price move after exit', actual: 'Actual exit',
    gross: 'Estimated from entry before costs', unhit: 'Level has not triggered', mark: 'Marked at the latest quote',
    close: 'Closed on instruction', progress: 'Channel reported', observed: 'From our entry at receipt',
    voice: 'Some voice messages have no transcript. This review uses written instructions.',
    actualTab: '0.01 · Actual', comparisonTab: '0.02 · Simulation', comparisonLevels: '20% daily goal · 75-pip SL',
    comparisonGross: 'Estimated before costs', comparisonBest: 'Best move before exit', noQuotes: 'Waiting for quotes',
    elapsed: '{time} after entry', minute: 'min', second: 'sec',
    noComparison: 'No simulations for this day yet.', noOutcome: 'No SL or TP hit yet',
    dayTarget: 'Daily goal', candleChart: 'Trade chart', enter: 'Entry', exit: 'Exit',
    scenario: 'Performance mode', tp75Tab: '$1,000 · TP75', tp75AddonsTab: '$1,000 · TP75 with add-ons',
    addon: 'Add-on', addonsResult: 'Add-on P&L',
    tp75Levels: '10% daily goal · Adaptive size and TP1 · 50-pip SL',
    tp200Tab: 'TP200 · 2 × 0.10', tp200Levels: '200-pip TP1 · 100-pip SL · Trailing stop', historyDays: '14 days',
    channelClose: 'Closed on channel instruction',
    openingBalance: 'Day opening balance', paperBalance: 'Current balance', order: 'Order', lot: 'lot',
    initialStop: 'Initial SL', activeStop: 'Current SL', stopHistory: 'Stop adjustments',
    pendingLimit: 'Limit entry pending', cancelledLimit: 'Limit order cancelled',
    fees: 'Commission', exitLevel: 'Level',
    paperGoal: 'Realized profit reached the daily goal. New entries resume tomorrow.',
    paperPaused: 'Simulation starts with the first signal.', firstTracked: 'Simulation start',
    moveBreakEven: 'Break-even', moveTrailing: 'Trailing stop', moveGoal: 'Daily-goal stop', dayEnd: 'Day close',
    zoomIn: 'Zoom in', zoomOut: 'Zoom out', resetChart: 'Reset zoom',
  },
  uz: {
    title: 'Savdo natijalari', week: 'Hafta', month: 'Oy', net: 'Sof natija',
    days: 'Savdo kunlari', wins: 'Foydali kunlar', losses: 'Zararli kunlar', positions: 'Yopilgan pozitsiyalar',
    positive: 'Foydali', negative: 'Zararli', stops: 'Stop bilan', loading: 'Natijalar yuklanmoqda…',
    unavailable: 'Natijalar hozircha mavjud emas', noTrades: 'Yopilgan pozitsiyalar yo‘q', future: 'Kelgusi kun',
    untracked: 'Hisob davridan tashqari', unknown: 'Ayrim natijalar tasdiqlanmagan', all: 'Hammasi',
    fullMonth: 'Butun oy', weekend: 'Dam olish kuni', flat: 'Nol natija',
    opened: 'Ochilgan pozitsiyalar', entryOnly: 'Pozitsiyalar ochilgan, yopilish bo‘lmagan',
    dayNote: 'Kun izohi', goalReached: 'Kunlik maqsadga erishildi.', dayWin: 'Yopilgan pozitsiyalar foyda keltirdi.',
    dayLoss: 'Yopilgan pozitsiyalar zarar keltirdi.', simulationNet: 'Maqsaddan keyingi simulyatsiya natijasi xarajatlardan oldin {amount}.',
    simulationOpen: 'Simulyatsiyada {count} ta pozitsiya hali ochiq.',
    review: 'Chiqishdan keyin', fixed: 'Dastlabki SL va TP bilan', channel: 'Kanalning yozma ko‘rsatmalari bo‘yicha',
    best: 'Chiqishdan keyingi eng yaxshi narx', worst: 'Chiqishdan keyingi eng yomon narx', actual: 'Haqiqiy chiqish',
    gross: 'Kirish narxidan xarajatlargacha taxmin', unhit: 'Darajaga hali yetilmadi', mark: 'Oxirgi kotirovka bo‘yicha baho',
    close: 'Ko‘rsatma bo‘yicha yopildi', progress: 'Kanal xabar berdi', observed: 'Xabar kelganida kirish narximizdan',
    voice: 'Ayrim ovozli xabarlar matnga o‘girilmagan. Hisobda yozma ko‘rsatmalar ishlatilgan.',
    actualTab: '0,01 · Amalda', comparisonTab: '0,02 · Simulyatsiya', comparisonLevels: 'Kunlik maqsad 20% · SL 75 pips',
    comparisonGross: 'Xarajatlardan oldingi taxmin', comparisonBest: 'Chiqishgacha eng katta ijobiy harakat', noQuotes: 'Kotirovkalar kutilmoqda',
    elapsed: 'Kirishdan {time} keyin', minute: 'daq', second: 'soniya',
    noComparison: 'Bu kun uchun hozircha hisob-kitob yo‘q.', noOutcome: 'SL yoki TP hali ishlamadi',
    dayTarget: 'Kunlik maqsad', candleChart: 'Savdo grafigi', enter: 'Kirish', exit: 'Chiqish',
    scenario: 'Statistika rejimi', tp75Tab: '$1 000 · TP75', tp75AddonsTab: '$1 000 · TP75 qo‘shimcha kirish bilan',
    addon: 'Qo‘shimcha kirish', addonsResult: 'Qo‘shimcha kirishlar natijasi',
    tp75Levels: 'Kunlik maqsad 10% · Lot va TP1 qoldiqqa mos · SL 50 pips',
    tp200Tab: 'TP200 · 2 × 0,10', tp200Levels: 'TP1 200 · SL 100 pips · Treyling', historyDays: '14 kun',
    channelClose: 'Kanal buyrug‘i bilan yopildi',
    openingBalance: 'Kun boshidagi balans', paperBalance: 'Joriy balans', order: 'Order', lot: 'lot',
    initialStop: 'Dastlabki SL', activeStop: 'Joriy SL', stopHistory: 'Stop o‘zgarishlari',
    pendingLimit: 'Limit orderi kirishni kutmoqda', cancelledLimit: 'Limit orderi bekor qilindi',
    fees: 'Komissiya', exitLevel: 'Daraja',
    paperGoal: 'Yopilgan foyda kunlik maqsadga yetdi. Yangi kirishlar ertaga davom etadi.',
    paperPaused: 'Simulyatsiya birinchi signal bilan boshlanadi.', firstTracked: 'Simulyatsiya boshlanishi',
    moveBreakEven: 'Zararsiz chiqish', moveTrailing: 'Treyling', moveGoal: 'Kunlik maqsad stopi', dayEnd: 'Kun oxiri',
    zoomIn: 'Kattalashtirish', zoomOut: 'Kichraytirish', resetChart: 'Masshtabni tiklash',
  },
};

const asDate = (day: string) => new Date(`${day}T00:00:00Z`);
const weekday = (day: string) => (asDate(day).getUTCDay() + 6) % 7;
const TABS = ['week', 'month'] as const;
const SCENARIOS = ['actual', 'comparison', 'tp75', 'tp75_addons', 'tp200'] as const;

function segmentStyle(count: number, selected: number): CSSProperties {
  return { '--segments': count, '--segment': selected } as CSSProperties;
}

function calendarWeeks(days: Day[]) {
  if (!days.length) return [];
  const entries: (Day | null)[] = [...Array<null>(weekday(days[0]!.date)).fill(null), ...days];
  while (entries.length % 7) entries.push(null);
  return Array.from({ length: entries.length / 7 }, (_, i) => entries.slice(i * 7, i * 7 + 7));
}

function periodTotals(days: Day[]) {
  return {
    net: days.reduce((sum, day) => sum + Math.round(day.net * 100), 0) / 100,
    active_days: days.filter(day => day.positions || day.opened).length,
    win_days: days.filter(day => day.state === 'win').length,
    loss_days: days.filter(day => day.state === 'loss').length,
    unknown: days.reduce((sum, day) => sum + day.unknown, 0),
  };
}

function comparisonDays(days: Day[], mode: Exclude<Scenario, 'actual'>, paperStart?: string | null, through?: string | null) {
  const simulated = days.map((day): Day => {
    const isPaper = mode !== 'comparison';
    const paper = isPaper ? day[mode] : undefined;
    const opened = isPaper ? paper?.signals.flatMap(signal => signal.orders) ?? [] : day.comparison?.opened ?? [];
    const results = opened.flatMap(trade => trade.result ? [trade.result] : []);
    const counts = paper?.counts;
    const positionCount = counts?.closed ?? results.length;
    const openedCount = counts?.opened ?? opened.length;
    const net = paper?.net ?? results.reduce((sum, point) => sum + Math.round(point.gross * 100), 0) / 100;
    const stops = results.filter(point => point.cause === 'sl').length;
    const unavailable = mode === 'tp200' ? !paper && (!through || day.date > through) : day.state === 'untracked';
    const state = day.state === 'future' ? day.state
      : unavailable || (isPaper && paperStart && day.date < paperStart) ? 'untracked'
      : net > 0 ? 'win' : net < 0 ? 'loss' : positionCount ? 'flat' : (counts?.open ?? openedCount) ? 'open'
      : day.weekend ? 'weekend' : 'idle';
    const wins = isPaper ? results.filter(point => 'net' in point && Number(point.net) > 0).length : results.length - stops;
    const losses = isPaper ? results.filter(point => 'net' in point && Number(point.net) < 0).length : stops;
    return { ...day, state, net, level: undefined,
      positions: positionCount, opened: openedCount, unknown: 0, wins: counts?.wins ?? wins,
      losses: counts?.losses ?? losses, stops: counts?.stops ?? stops };
  });
  for (const state of ['win', 'loss']) {
    const matching = simulated.filter(day => day.state === state);
    const max = Math.max(0, ...matching.map(day => Math.abs(day.net)));
    for (const day of matching) {
      const size = Math.abs(day.net);
      day.level = 1 + Number(size > max / 3) + Number(size > 2 * max / 3);
    }
  }
  return simulated;
}

function TradeChart(props: React.ComponentProps<typeof PerformanceCandles>) {
  const [expanded, setExpanded] = useState(false);
  return <details className="performance__chart" onToggle={event => setExpanded(event.currentTarget.open)}>
    <summary>{props.heading}</summary>
    {expanded && <Suspense fallback={<p role="status">{props.loading}</p>}><PerformanceCandles {...props} /></Suspense>}
  </details>;
}

export default function Performance() {
  const lang = document.documentElement.lang;
  const locale: Locale = lang === 'ru' || lang === 'uz' ? lang : 'en';
  const t = copy[locale];
  const [snapshot, setSnapshot] = useState<Snapshot>();
  const [failed, setFailed] = useState(false);
  const [scenario, setScenario] = useState<Scenario>('actual');
  const scenarioMenu = useRef<HTMLDetailsElement>(null);
  const scenarioTrigger = useRef<HTMLElement>(null);
  const comparison = scenario === 'comparison';
  const paperScenario = scenario === 'actual' || scenario === 'comparison' ? undefined : scenario;
  const classic = scenario === 'tp200';
  const simulated = scenario !== 'actual';
  const labels = { actual: t.actualTab, comparison: t.comparisonTab, tp75: t.tp75Tab,
    tp75_addons: t.tp75AddonsTab, tp200: t.tp200Tab };
  const [tab, setTab] = useState<'week' | 'month'>('week');
  const [selected, setSelected] = useState<string>();
  const [monthWeek, setMonthWeek] = useState<number>();

  useEffect(() => {
    const controller = new AbortController();
    async function refresh() {
      try {
        const response = await fetch('/api/performance', { signal: controller.signal });
        if (!response.ok) throw new Error(String(response.status));
        const data: Snapshot = await response.json();
        setSnapshot(data);
        setFailed(false);
      } catch {
        if (!controller.signal.aborted) setFailed(true);
      }
    }
    void refresh();
    const timer = window.setInterval(() => void refresh(), 60_000);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, []);

  useEffect(() => {
    function closeOutside(event: PointerEvent) {
      if (scenarioMenu.current?.open && event.target instanceof Node && !scenarioMenu.current.contains(event.target)) {
        scenarioMenu.current.open = false;
      }
    }
    document.addEventListener('pointerdown', closeOutside);
    return () => document.removeEventListener('pointerdown', closeOutside);
  }, []);

  const paperStart = classic ? snapshot?.tp200_start : paperScenario === 'tp75_addons' ? snapshot?.tp75_addons_start : snapshot?.tp75_start;
  const period = classic && tab === 'month' ? snapshot?.tp200_history : snapshot?.[tab];
  const days = period ? (scenario === 'actual' ? period.days : comparisonDays(period.days, scenario, paperStart, snapshot?.tp200_through)) : [];
  const weeks = calendarWeeks(days);
  const hasMonthWeeks = !classic && tab === 'month';
  const monthWeeks = hasMonthWeeks ? weeks : [];
  const chosenWeek = hasMonthWeeks && monthWeek !== undefined ? monthWeeks[monthWeek] : undefined;
  const visible = chosenWeek ? [chosenWeek] : weeks;
  const cells = visible.flat();
  const visibleDays = cells.filter((item): item is Day => item !== null);
  const inactive = new Set(period?.days.filter(item => item.weekend && !item.positions && !item.opened
    && !item.comparison?.opened.length && !item.tp75?.signals.length && !item.tp75_addons?.signals.length
    && !item.tp200?.signals.length && !(item.simulation?.closed || item.simulation?.open)).map(item => item.date));
  const selectable = visibleDays.filter(item => !inactive.has(item.date));
  const todayVisible = visibleDays.some(item => item.date === snapshot?.today);
  const available = selectable.filter(item => item.state !== 'future' && item.state !== 'untracked');
  const day = selectable.find(item => item.date === selected)
    ?? selectable.find(item => item.date === snapshot?.today)
    ?? (classic ? available.filter(item => item.positions || item.opened).at(-1) ?? available.at(-1)
      : todayVisible ? available.at(-1) : available[0])
    ?? selectable[0];
  const paperDay = day && paperScenario ? day[paperScenario] : undefined;
  const dayIndex = day ? cells.indexOf(day) : 0;
  const totals = simulated || chosenWeek ? periodTotals(visibleDays) : period;
  const money = new Intl.NumberFormat(locale, { style: 'currency', currency: paperScenario ? 'USD' : snapshot?.currency ?? 'USD', signDisplay: 'exceptZero' });
  const dayAmount = new Intl.NumberFormat(locale, { notation: 'compact', maximumFractionDigits: 2, signDisplay: 'exceptZero' });
  const longDate = new Intl.DateTimeFormat(locale, { dateStyle: 'long', timeZone: 'UTC' });
  const dateRange = new Intl.DateTimeFormat(locale, { day: 'numeric', month: 'long', timeZone: 'UTC' });
  const monthLabel = new Intl.DateTimeFormat(locale, { month: 'long', year: 'numeric', timeZone: 'UTC' });
  const shortDay = new Intl.DateTimeFormat(locale, { weekday: 'short', timeZone: 'UTC' });
  const quoteTime = new Intl.DateTimeFormat(locale, { timeStyle: 'short', timeZone: snapshot?.timezone ?? 'Asia/Tashkent' });
  const tradeTime = new Intl.DateTimeFormat(locale, { timeStyle: 'medium', timeZone: snapshot?.timezone ?? 'Asia/Tashkent' });
  const whole = new Intl.NumberFormat(locale, { maximumFractionDigits: 0 });
  const price = new Intl.NumberFormat(locale, { maximumFractionDigits: 3 });
  const stateText = (item: Day) => item.state === 'future' ? t.future
    : item.state === 'untracked' ? t.untracked : item.state === 'weekend' ? t.weekend
    : item.state === 'idle' ? (simulated ? t.noComparison : t.noTrades)
    : item.state === 'flat' ? t.flat : item.state === 'open' ? (simulated ? t.noOutcome : t.entryOnly)
    : item.unknown ? t.unknown : money.format(item.net);
  const note = day && [
    day.goal_reached ? t.goalReached : day.state === 'win' ? t.dayWin : day.state === 'loss' ? t.dayLoss : stateText(day),
    day.simulation && day.simulation.closed > 0 && t.simulationNet.replace('{amount}', money.format(day.simulation.gross)),
    day.simulation && day.simulation.open > 0 && t.simulationOpen.replace('{count}', String(day.simulation.open)),
  ].filter(Boolean).join(' ');
  const calendarLabel = period && (!classic && tab === 'month' && !chosenWeek
    ? monthLabel.format(asDate(period.start))
    : dateRange.formatRange(asDate(visibleDays[0]?.date ?? period.start), asDate(visibleDays.at(-1)?.date ?? period.end)));
  const periodKey = `${scenario}-${tab}-${monthWeek ?? 'all'}`;
  const totalLabel = comparison ? t.comparisonGross : t.net;
  const paperExit = (reason: string) => ({
    tp: 'TP1', sl: 'SL', breakeven: t.moveBreakEven,
    trailing: t.moveTrailing, day_goal: t.moveGoal, day_end: t.dayEnd,
    channel_close: t.channelClose,
  })[reason] ?? reason;

  return (
    <main className="performance" aria-label={t.title}>
      {!snapshot || !period || !totals ? (
        <p className="performance__status" role="status">{failed ? t.unavailable : t.loading}</p>
      ) : <>
        <section className="performance__summary" aria-label={totalLabel}>
          <div className="performance__summary-bar">
            <div className="performance__summary-label" aria-hidden="true">{totalLabel}
              {simulated && <small className="performance__levels">{classic ? t.tp200Levels : paperScenario ? t.tp75Levels : t.comparisonLevels}</small>}
            </div>
            <details className="performance__mode" ref={scenarioMenu} onKeyDown={event => {
              if (event.key === 'Escape' && event.currentTarget.open) {
                event.currentTarget.open = false;
                scenarioTrigger.current?.focus();
              }
            }}>
              <summary ref={scenarioTrigger} aria-label={`${t.scenario} — ${labels[scenario]}`}>
                <span>{labels[scenario]}</span>
                <svg aria-hidden="true" viewBox="0 0 16 16" fill="none"><path d="m4 6 4 4 4-4" /></svg>
              </summary>
              <div className="performance__mode-options" role="group" aria-label={t.scenario}>
                {SCENARIOS.map(mode => <button key={mode} type="button" aria-pressed={mode === scenario} onClick={() => {
                  setScenario(mode);
                  if (mode === 'tp200' || classic) {
                    setTab(mode === 'tp200' ? 'month' : 'week'); setSelected(undefined); setMonthWeek(undefined);
                  }
                  if (scenarioMenu.current) scenarioMenu.current.open = false;
                  scenarioTrigger.current?.focus();
                }}>
                  {labels[mode]}
                  {mode === scenario && <svg aria-hidden="true" viewBox="0 0 16 16" fill="none"><path d="m3 8 3 3 7-7" /></svg>}
                </button>)}
              </div>
            </details>
          </div>
          <div key={periodKey} className="performance__swap performance__summary-content">
            <dl className="performance__total">
              <dt className="performance__sr-only">{totalLabel}</dt>
              <dd data-sign={Math.sign(totals.net)}>{simulated && !visibleDays.some(item => item.positions) ? '—' : money.format(totals.net)}</dd>
            </dl>
            <dl className="performance__metrics">
              {[[t.days, totals.active_days], [t.wins, totals.win_days], [t.losses, totals.loss_days]].map(([label, value]) => (
                <div key={label}><dt>{label}</dt><dd>{value}</dd></div>
              ))}
            </dl>
          </div>
          {totals.unknown > 0 && <p role="status">{t.unknown} ({totals.unknown})</p>}
        </section>
        <section className="performance__calendar" aria-label={classic && tab === 'month' ? t.historyDays : t[tab]}>
          <div className="performance__calendar-bar">
            <h2 key={periodKey} className="performance__swap">{calendarLabel}</h2>
            <div className="performance__segments performance__period" role="group" aria-label={`${t.week} / ${classic ? t.historyDays : t.month}`}
              style={segmentStyle(TABS.length, TABS.indexOf(tab))}>
              <span className="performance__thumb" aria-hidden="true" />
              {TABS.map(value => (
                <button key={value} type="button" aria-pressed={tab === value} onClick={() => {
                  if (tab !== value) {
                    setTab(value); setSelected(undefined); setMonthWeek(undefined);
                  }
                }}>{classic && value === 'month' ? t.historyDays : t[value]}</button>
              ))}
            </div>
          </div>
          <div className="performance__weeks-panel" data-expanded={hasMonthWeeks} inert={!hasMonthWeeks}>
            <div className="performance__weeks-clip">
              <div className="performance__segments performance__weeks" role="group" aria-label={t.week}
                style={segmentStyle(monthWeeks.length + 1, monthWeek === undefined ? 0 : monthWeek + 1)}>
                <span className="performance__thumb" aria-hidden="true" />
                <button type="button" aria-label={t.fullMonth} aria-pressed={monthWeek === undefined} onClick={() => {
                  if (monthWeek !== undefined) { setMonthWeek(undefined); setSelected(undefined); }
                }}>{t.all}</button>
                {monthWeeks.map((_, index) => (
                  <button key={index} type="button" aria-label={`${t.week} ${index + 1}`} aria-pressed={monthWeek === index}
                    onClick={() => {
                      if (monthWeek !== index) { setMonthWeek(index); setSelected(undefined); }
                    }}>
                    {index + 1}
                  </button>
                ))}
              </div>
            </div>
          </div>
          <div className="performance__weekdays" aria-hidden="true">
            {Array.from({ length: 7 }, (_, i) => <span className="performance__weekday" key={`w${i}`}>
              {shortDay.format(new Date(Date.UTC(2024, 0, i + 1)))}
            </span>)}
          </div>
          <div className="performance__grid-frame" style={{ '--rows': visible.length } as CSSProperties}>
            <div key={periodKey} className="performance__grid performance__swap">
              {cells.map((item, index) => item ? (
                <button key={item.date} type="button" data-state={item.state} data-level={item.level} disabled={inactive.has(item.date)}
                  aria-pressed={day?.date === item.date} aria-current={item.date === snapshot.today ? 'date' : undefined}
                  aria-label={`${longDate.format(asDate(item.date))}: ${stateText(item)}`}
                  onClick={() => setSelected(item.date)}>
                  <b>{Number(item.date.slice(-2))}</b>
                  {item.positions > 0 && <small>{dayAmount.format(item.net)}</small>}
                </button>
              ) : <span aria-hidden="true" key={`e${index}`} />)}
              {day && <span className="performance__selection" aria-hidden="true" style={{
                '--column': dayIndex % 7, '--row': Math.floor(dayIndex / 7),
              } as CSSProperties} />}
            </div>
          </div>
        </section>
        {day && <section className="performance__detail" aria-live="polite">
          <div className="performance__swap" key={`${scenario}-${day.date}`}>
            <div className="performance__detail-heading">
              <h2>{longDate.format(asDate(day.date))}</h2>
              {day.positions > 0 && <strong data-sign={Math.sign(day.net)}>{money.format(day.net)}</strong>}
            </div>
            {!simulated && day.unknown > 0 && day.goal_reached && <p>{t.unknown} ({day.unknown})</p>}
            {day.positions || day.opened ? <dl className="performance__metrics performance__detail-metrics">
              {(comparison ? [['TP', day.wins], ['SL', day.stops], [t.noOutcome, day.opened - day.positions]]
                : [[t.opened, day.opened], [t.positions, day.positions], [t.positive, day.wins],
                  [t.negative, day.losses], [t.stops, day.stops]]).map(([label, value]) => (
                <div key={label}><dt>{label}</dt><dd>{value}</dd></div>
              ))}
            </dl> : null}
            {!simulated && <div className="performance__note">
              <h3>{t.dayNote}</h3>
              <p>{note}</p>
            </div>}
            {comparison && day.comparison && <div className="performance__note">
              <h3>{t.dayTarget} {money.format(day.comparison.target)}</h3>
              {day.comparison.reached && <p>{t.goalReached}</p>}
            </div>}
            {comparison && !day.opened && <div className="performance__note"><p>{stateText(day)}</p></div>}
            {paperScenario && <div className="performance__note">
              {paperDay ? <>
                {paperDay.target !== null && <h3>{t.dayTarget} {money.format(paperDay.target)}</h3>}
                <p>{t.openingBalance} {money.format(paperDay.opening)} · {t.paperBalance} {money.format(paperDay.balance)}</p>
                {paperScenario === 'tp75_addons' && <p>{t.addonsResult} {money.format(paperDay.addons_net ?? 0)}</p>}
                {paperDay.reached && <p>{t.paperGoal}</p>}
              </> : <p>{paperStart ? stateText(day) : t.paperPaused}</p>}
              {paperStart && day.state === 'untracked' && <p>{t.firstTracked} {longDate.format(asDate(paperStart))}</p>}
            </div>}
            {paperScenario ? paperDay?.signals.map(signal => <article className="performance__review" key={`${signal.opened_at}-${signal.kind}`}>
              <h3>{signal.kind === 'addon' && `${t.addon} · `}{signal.side.toUpperCase()} {price.format(signal.entry)}
                <small>{t.enter} {tradeTime.format(signal.opened_at * 1000)}</small></h3>
              {signal.orders.map((order, index) => {
                const result = order.result;
                const entry = order.entry ?? signal.entry;
                const openedAt = order.opened_at === undefined ? signal.opened_at : order.opened_at;
                const trade = openedAt === null ? null : { ...order, side: signal.side, entry, opened_at: openedAt, sl: order.initial_sl };
                return <div className="performance__paper-order" key={index}>
                  <h4>{t.order} {index + 1} · {new Intl.NumberFormat(locale, { maximumFractionDigits: 2 }).format(order.lots)} {t.lot}</h4>
                  {order.entry !== undefined && <p>{t.enter} {price.format(entry)}
                    {openedAt !== null && <> · {tradeTime.format(openedAt * 1000)}</>}
                  </p>}
                  <p>{t.initialStop} {price.format(order.initial_sl)}
                    {order.tp !== null && <> · TP1 {price.format(order.tp)}</>}
                    {!result && order.sl !== order.initial_sl && <> · {t.activeStop} {price.format(order.sl)}</>}
                  </p>
                  <dl className="performance__review-rows"><div>
                    <dt>{result ? <>{paperExit(result.cause)} · {price.format(result.price)} · {tradeTime.format(result.at * 1000)}
                      <small>{result.level !== null && <>{t.exitLevel} {price.format(result.level)} · </>}{t.fees} {money.format(-result.fee)}</small>
                    </> : order.cancelled_at !== undefined ? t.cancelledLimit : openedAt === null ? t.pendingLimit : t.unhit}</dt>
                    <dd data-sign={result ? Math.sign(result.net) : undefined}>{result ? money.format(result.net) : '—'}</dd>
                  </div></dl>
                  {index === 1 && signal.stop_moves.length > 0 && <details className="performance__chart">
                    <summary>{t.stopHistory}</summary>
                    <ul className="performance__stop-moves">{signal.stop_moves.map((move, i) => <li key={i}>
                      {tradeTime.format(move.at * 1000)} · {paperExit(move.cause)} · {price.format(move.price)}
                    </li>)}</ul>
                  </details>}
                  {trade && <TradeChart day={day.date} scenario={paperScenario} trade={trade} heading={t.candleChart} enter={t.enter} exit={t.exit}
                    loading={t.loading} noQuotes={t.noQuotes} price={price} time={quoteTime}
                    zoomIn={t.zoomIn} zoomOut={t.zoomOut} reset={t.resetChart} />}
                </div>;
              })}
            </article>) : comparison ? day.comparison?.opened.map((trade, index) => {
              const result = trade.result;
              const elapsedSeconds = result ? Math.max(0, Math.round(result.at - trade.opened_at)) : null;
              const elapsed = elapsedSeconds === null ? null : [
                elapsedSeconds >= 60 ? `${whole.format(Math.floor(elapsedSeconds / 60))} ${t.minute}` : '',
                `${whole.format(elapsedSeconds % 60)} ${t.second}`,
              ].filter(Boolean).join(' ');
              const pips = trade.tp === null || !day.comparison?.pip ? null : Math.abs(trade.tp - trade.entry) / day.comparison.pip;
              return <div className="performance__review" key={`${trade.opened_at}-${index}`}>
                <h3>{trade.side.toUpperCase()} {price.format(trade.entry)}
                  <small>{t.enter} {tradeTime.format(trade.opened_at * 1000)}</small></h3>
                {trade.tp !== null && pips !== null && <p>TP {price.format(trade.tp)} · {price.format(pips)} pips</p>}
                <dl className="performance__review-rows"><div>
                  <dt>{result ? <>{result.cause.toUpperCase()} · {price.format(result.price)} · {tradeTime.format(result.at * 1000)}</>
                    : t.unhit}
                    {elapsed !== null && <small>{t.elapsed.replace('{time}', elapsed)}</small>}
                    <small>{t.comparisonBest} {price.format(trade.best_pips)} pips</small>
                  </dt>
                  <dd data-sign={result ? Math.sign(result.gross) : undefined}>{result ? money.format(result.gross) : '—'}</dd>
                </div></dl>
                <TradeChart day={day.date} trade={trade} heading={t.candleChart} enter={t.enter} exit={t.exit}
                  loading={t.loading} noQuotes={t.noQuotes} price={price} time={quoteTime}
                  zoomIn={t.zoomIn} zoomOut={t.zoomOut} reset={t.resetChart} />
              </div>;
            }) : day.reviews?.map((review, index) => {
              const rows = review.last ? [
                { label: t.fixed, point: review.fixed },
                ...review.targets.map(target => ({ label: `TP${target.number} · ${price.format(target.price)}`, point: target.result })),
                { label: t.channel, point: review.channel ?? review.last },
                { label: t.best, point: review.best },
                { label: t.worst, point: review.worst },
              ] : [];
              return <div className="performance__review" key={index}>
                <h3>{t.review} <small>{review.side.toUpperCase()} {price.format(review.entry)}</small></h3>
                <p>{t.actual} {price.format(review.exit)} · {quoteTime.format(review.closed_at * 1000)}
                  {review.actual_net !== null && <> · {money.format(review.actual_net)}</>}</p>
                {rows.length > 0 && <p>{t.gross}</p>}
                {rows.length > 0 && <dl className="performance__review-rows">
                  {rows.map(({ label, point }) => <div key={label}>
                    <dt>{label}{point?.cause === 'channel_close' && <small>{t.close}</small>}
                      {label === t.channel && !review.channel && <small>{t.mark}</small>}
                      {point && <small>{price.format(point.price)} · {quoteTime.format(point.at * 1000)}{point.cause === 'sl' ? ' · SL' : ''}</small>}
                    </dt>
                    <dd data-sign={point ? Math.sign(point.gross) : undefined}>{point ? money.format(point.gross) : t.unhit}</dd>
                  </div>)}
                </dl>}
                {review.milestones.map(item => <p key={item.at}>
                  {t.progress} {item.pips !== null && `${price.format(item.pips)} pips`}
                  {item.target !== null && ` · TP${item.target} ✓`} · {quoteTime.format(item.at * 1000)}.
                  {item.observed_pips !== null && <> {t.observed} {price.format(item.observed_pips)} pips.</>}
                </p>)}
                {review.unread_voice > 0 && <p>{t.voice}</p>}
              </div>;
            })}
          </div>
        </section>}
      </>}
    </main>
  );
}
