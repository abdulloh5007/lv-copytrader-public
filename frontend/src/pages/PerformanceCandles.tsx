import { useEffect, useId, useRef, useState } from 'react';

type Candle = [at: number, open: number, high: number, low: number, close: number];
type Quotes = { interval: number; bid: Candle[]; ask: Candle[]; live?: boolean; after?: number | null };
type Level = { label: string; price: number; kind: 'entry' | 'sl' | 'tp' };
export type ComparisonTrade = {
  side: string; entry: number; opened_at: number; sl: number; tp: number | null; best_pips: number;
  result: { at: number; price: number; gross: number; cause: string } | null;
};

type Props = {
  day: string; scenario?: "tp75" | "tp75_addons" | "tp200"; trade: ComparisonTrade; heading: string; enter: string; exit: string;
  loading: string; noQuotes: string; price: Intl.NumberFormat; time: Intl.DateTimeFormat;
  fillingCandles: string; availableCandles: string;
  zoomIn: string; zoomOut: string; reset: string;
};
type View = { start: number; span: number };
type Pointer = { x: number; y: number };
const width = 440;
const height = 300;
const plot = { left: 11, right: width - 60, top: 13, bottom: height - 26 };
const plotWidth = plot.right - plot.left;
const clamp = (value: number, min: number, max: number) => Math.max(min, Math.min(max, value));
const spanLimit = (span: number, total: number) => clamp(span, Math.min(6, total), total);

function limitView(start: number, span: number, total: number): View {
  const size = spanLimit(span, total);
  return { start: clamp(start, 0, total - size), span: size };
}

const quoteCache = new Map<string, { expires: number; request: Promise<Quotes> }>();

function loadQuotes(day: string, scenario: Props["scenario"], opened: number, closed?: number) {
  const query = new URLSearchParams({ chart: day, opened_ms: String(Math.round(opened * 1000)) });
  if (scenario) query.set('scenario', scenario);
  if (closed !== undefined) query.set('closed_ms', String(Math.round(closed * 1000)));
  const key = query.toString();
  const cached = quoteCache.get(key);
  if (cached && cached.expires > Date.now()) return cached.request;
  const request = fetch('/api/performance?' + key, { credentials: 'omit' })
    .then(response => {
      if (!response.ok) throw new Error(String(response.status));
      return response.json() as Promise<Quotes>;
    }).catch(error => {
      if (quoteCache.get(key)?.request === request) quoteCache.delete(key);
      throw error;
    });
  quoteCache.set(key, { expires: Date.now() + 30_000, request });
  if (quoteCache.size > 64) {
    const oldest = quoteCache.keys().next().value;
    if (oldest !== undefined) quoteCache.delete(oldest);
  }
  return request;
}

export default function PerformanceCandles(props: Props) {
  const { day, scenario, trade, loading, noQuotes } = props;
  const [quotes, setQuotes] = useState<Quotes>();
  const [failed, setFailed] = useState(false);
  const opened = trade.opened_at;
  const closed = trade.result?.at;

  useEffect(() => {
    let active = true;
    let timer: number;
    async function refresh() {
      try {
        const data = await loadQuotes(day, scenario, opened, closed);
        if (!active) return;
        setQuotes(data);
        setFailed(false);
        if (!data.live) return;
      } catch {
        if (!active) return;
        setFailed(true);
      }
      timer = window.setTimeout(refresh, 30_000);
    }
    void refresh();
    return () => { active = false; window.clearTimeout(timer); };
  }, [day, scenario, opened, closed]);

  if (!quotes) return <p role="status">{failed ? noQuotes : loading}</p>;
  const series = trade.side === 'sell' ? quotes.ask : quotes.bid;
  const interval = quotes.interval;
  if (!series.length) return <p>{noQuotes}</p>;
  const after = quotes.after;
  return <>
    <CandlePlot {...props} candles={series} interval={interval} />
    {after != null && after < 20 && <p className="performance__chart-values" role="status">
      {(quotes.live ? props.fillingCandles : props.availableCandles).replace('{count}', String(after))}
    </p>}
  </>;
}

function CandlePlot({ candles, interval, trade, heading, enter, exit, price, time, zoomIn, zoomOut, reset }: Props & {
  candles: Candle[]; interval: number;
}) {
  const total = candles.length;
  const initial = { start: 0, span: total };
  const [zoomedView, setView] = useState<View>();
  const [selected, setSelected] = useState<number>();
  const svg = useRef<SVGSVGElement>(null);
  const pointers = useRef(new Map<number, Pointer>());
  const clip = useId();
  const { start, span } = zoomedView ? limitView(zoomedView.start, zoomedView.span, total) : initial;
  const lower = Math.floor(start);
  const visible = candles.slice(lower, Math.ceil(start + span));

  function adjust(factor: number, oldAnchor = .5, newAnchor = oldAnchor) {
    setSelected(undefined);
    setView(saved => {
      const previous = saved ?? initial;
      const size = spanLimit(previous.span * factor, total);
      return limitView(previous.start + previous.span * oldAnchor - size * newAnchor, size, total);
    });
  }

  function plotFraction(clientX: number, bounds: DOMRect) {
    return clamp(((clientX - bounds.left) * width / bounds.width - plot.left) / plotWidth, 0, 1);
  }

  useEffect(() => {
    const node = svg.current;
    if (!node) return;
    const wheel = (event: WheelEvent) => {
      const bounds = node.getBoundingClientRect();
      const chartX = (event.clientX - bounds.left) * width / bounds.width;
      if (chartX < plot.left || chartX > plot.right) return;
      event.preventDefault();
      setSelected(undefined);
      setView(saved => {
        const previous = saved ?? { start: 0, span: total };
        if (!event.ctrlKey && Math.abs(event.deltaX) > Math.abs(event.deltaY)) {
          return limitView(previous.start + event.deltaX * previous.span / bounds.width, previous.span, total);
        }
        const delta = clamp(event.deltaY * (event.deltaMode === 1 ? 16 : 1), -240, 240);
        const size = spanLimit(previous.span * Math.exp(delta * .0035), total);
        const anchor = (chartX - plot.left) / plotWidth;
        return limitView(previous.start + (previous.span - size) * anchor, size, total);
      });
    };
    node.addEventListener('wheel', wheel, { passive: false });
    return () => node.removeEventListener('wheel', wheel);
  }, [total]);

  const levels: Level[] = [{ label: enter, price: trade.entry, kind: 'entry' }, { label: 'SL', price: trade.sl, kind: 'sl' }];
  if (trade.tp !== null) levels.push({ label: 'TP', price: trade.tp, kind: 'tp' });
  const prices = [...levels.map(level => level.price), ...(trade.result ? [trade.result.price] : [])];
  const min = visible.reduce((value, candle) => Math.min(value, candle[3]), Math.min(...prices));
  const max = visible.reduce((value, candle) => Math.max(value, candle[2]), Math.max(...prices));
  const pad = Math.max((max - min) * .12, .001);
  const step = plotWidth / span;
  const x = (index: number) => plot.left + (index - start + .5) * step;
  const y = (value: number) => plot.top + (max + pad - value) / (max - min + 2 * pad) * (plot.bottom - plot.top);
  const body = Math.min(12, step * .64);
  const sell = trade.side === 'sell';
  const place = (at: number, value: number, label: string, down: boolean) => {
    const i = candles.findIndex(([bucket]) => bucket <= at && at < bucket + interval);
    if (i < 0) return null;
    const offset = (at - candles[i]![0]) / interval - .5;
    return { x: x(i) + offset * step, y: y(value), at, value, label, down };
  };
  const opening = place(trade.opened_at, trade.entry, sell ? 'SELL' : 'BUY', sell);
  const closing = trade.result ? place(trade.result.at, trade.result.price, exit, !sell) : null;
  const scale = Array.from({ length: 7 }, (_, i) => max + pad - i * (max - min + 2 * pad) / 6);
  const labelEvery = Math.max(1, Math.round(84 / step));
  const current = candles[selected ?? -1];
  return <>
    <div className="performance__chart-labels">
      <span>M{interval / 60} · {trade.side === 'sell' ? 'Ask' : 'Bid'}</span>
      {levels.map(level => <span data-level={level.kind} key={level.kind}>{level.label} {price.format(level.price)}</span>)}
      {trade.result && <span data-level="exit">{exit} {price.format(trade.result.price)}</span>}
    </div>
    <div className="performance__chart-viewport" tabIndex={0} aria-label={heading} onKeyDown={event => {
      if (event.key === '+' || event.key === '=') adjust(.8);
      else if (event.key === '-') adjust(1.25);
      else if (event.key === '0') setView(undefined);
      else if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
        setView(saved => {
          const previous = saved ?? initial;
          return limitView(previous.start + (event.key === 'ArrowLeft' ? -1 : 1) * previous.span * .12, previous.span, total);
        });
      } else return;
      event.preventDefault();
    }}>
      <svg ref={svg} viewBox={`0 0 ${width} ${height}`} role="img" aria-label={heading}
        onPointerDown={event => {
          if (event.button !== 0 || pointers.current.size >= 2) return;
          event.currentTarget.setPointerCapture(event.pointerId);
          pointers.current.set(event.pointerId, { x: event.clientX, y: event.clientY });
          setSelected(undefined);
        }}
        onPointerMove={event => {
          const tracked = pointers.current;
          const bounds = event.currentTarget.getBoundingClientRect();
          const fraction = plotFraction(event.clientX, bounds);
          if (!tracked.has(event.pointerId)) {
            if (event.pointerType === 'mouse') {
              setSelected(clamp(Math.floor(start + fraction * span), 0, total - 1));
            }
            return;
          }
          const [oldA, oldB] = tracked.values();
          tracked.set(event.pointerId, { x: event.clientX, y: event.clientY });
          const [newA, newB] = tracked.values();
          if (oldA === undefined || newA === undefined) return;
          if (oldB !== undefined && newB !== undefined) {
            const oldDistance = Math.hypot(oldB.x - oldA.x, oldB.y - oldA.y);
            const newDistance = Math.hypot(newB.x - newA.x, newB.y - newA.y);
            if (oldDistance > 4 && newDistance > 4) adjust(oldDistance / newDistance,
              plotFraction((oldA.x + oldB.x) / 2, bounds), plotFraction((newA.x + newB.x) / 2, bounds));
          } else {
            // Retain movement past the plot edge while the pointer is captured.
            const change = (oldA.x - newA.x) * width / (bounds.width * plotWidth);
            setView(saved => {
              const previous = saved ?? initial;
              return limitView(previous.start + change * previous.span, previous.span, total);
            });
          }
        }}
        onLostPointerCapture={event => { pointers.current.delete(event.pointerId); }}
        onPointerLeave={() => setSelected(undefined)}>
        <defs><clipPath id={clip}><rect x={plot.left} y={plot.top} width={plotWidth} height={plot.bottom - plot.top} /></clipPath></defs>
        {scale.map(value => <g key={value} className="performance__chart-grid">
          <line x1={plot.left} x2={plot.right} y1={y(value)} y2={y(value)} />
          <text className="performance__chart-price" x={plot.right + 8} y={y(value) + 4}>{value.toFixed(2)}</text>
        </g>)}
        {visible.map(([at], index) => {
          const i = index + lower;
          if (i % labelEvery !== 0 || x(i) < plot.left || x(i) >= plot.right) return null;
          return <g key={at} className="performance__chart-grid">
            <line x1={x(i)} x2={x(i)} y1={plot.top} y2={plot.bottom} />
            <text className="performance__chart-time" x={x(i)} y={height - 8}>{time.format(at * 1000)}</text>
          </g>;
        })}
        <path className="performance__chart-axis" d={`M${plot.right} ${plot.top}V${plot.bottom}H${plot.left}`} />
        {levels.map(level => <line key={level.kind} className="performance__chart-level" data-level={level.kind}
          x1={plot.left} x2={plot.right} y1={y(level.price)} y2={y(level.price)} />)}
        <g clipPath={`url(#${clip})`}>
        {visible.map(([at, open, high, low, close], index) => {
          const i = index + lower;
          return <g key={at} data-time={at}>
          <g className="performance__candle" data-up={close >= open}>
            <line x1={x(i)} y1={y(high)} x2={x(i)} y2={y(low)} />
            <rect x={x(i) - body / 2} y={y(Math.max(open, close))} width={body} height={Math.max(1, Math.abs(y(close) - y(open)))} rx={.5} />
          </g>
          </g>;
        })}
        {opening && closing && <line className="performance__chart-route" data-action={sell ? 'sell' : 'buy'}
          x1={opening.x} y1={opening.y} x2={closing.x} y2={closing.y} />}
        {selected !== undefined && current && <line className="performance__chart-level" data-level="entry"
          x1={x(selected)} x2={x(selected)} y1={plot.top} y2={plot.bottom} />}
        </g>
        {[opening, closing].map((marker, i) => {
          if (!marker || marker.x < plot.left || marker.x > plot.right) return null;
          const labelX = Math.max(plot.left + 17, Math.min(plot.right - 17, marker.x));
          const labelY = Math.max(12, Math.min(plot.bottom - 2, marker.y + (marker.down ? -21 : 26)));
          return <g key={i} className="performance__chart-marker" data-action={marker.down ? 'sell' : 'buy'}
            data-level={i === 0 ? 'entry' : 'exit'}>
            <title>{marker.label} · {time.format(marker.at * 1000)} · {price.format(marker.value)}</title>
            <path d="M-3.5-15H3.5V-8H8L0 0L-8-8H-3.5Z"
              transform={`translate(${marker.x} ${marker.y}) scale(1 ${marker.down ? 1 : -1})`} />
            <text x={labelX} y={labelY}>{marker.label}</text>
          </g>;
        })}
      </svg>
    </div>
    <div className="performance__chart-controls">
      <button type="button" aria-label={zoomOut} disabled={span >= spanLimit(total, total)} onClick={() => adjust(1.3)}>−</button>
      <button type="button" aria-label={reset} onClick={() => { setView(undefined); setSelected(undefined); }}>↺</button>
      <button type="button" aria-label={zoomIn} disabled={span <= Math.min(6, total)} onClick={() => adjust(.77)}>+</button>
    </div>
    {current && <p className="performance__chart-values">{time.format(current[0] * 1000)}
      {' · '}{['O', 'H', 'L', 'C'].map((label, i) => `${label} ${price.format(current[i + 1]!)}`).join(' · ')}</p>}
  </>;
}
