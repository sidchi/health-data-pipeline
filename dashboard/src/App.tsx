import { type ChangeEvent, useEffect, useMemo, useState } from "react";
import {
  HrvChart,
  RecoveryChart,
  RestingHrChart,
  SleepChart,
  StrainChart,
} from "./components/Charts";
import { QualityBadges } from "./components/QualityBadges";
import { RelationshipCharts } from "./components/RelationshipCharts";
import { SummaryTiles } from "./components/SummaryTiles";
import {
  type DailyExport,
  DataError,
  listSources,
  parseDailyExport,
  summarize,
  toSeries,
} from "./data";
import { editRange, type Range, selectRange } from "./dateRange";
import {
  issuesInView,
  looksLikeQualityReport,
  parseQualityReport,
  qualityUrlFor,
  type QualityReport,
} from "./quality";

export const DEFAULT_DATA_URL = import.meta.env.VITE_DAILY_URL ?? "data/daily.json";
/**
 * The weekly insight reports. Docker Compose (nginx autoindex) and the static
 * demo site (tools/build_site.py) both serve them here; set
 * VITE_INSIGHTS_URL="" to hide the link where they are not published.
 */
export const DEFAULT_INSIGHTS_URL = import.meta.env.VITE_INSIGHTS_URL ?? "insights/";

const RANGES = [
  { label: "7 days", days: 7 },
  { label: "14 days", days: 14 },
  { label: "28 days", days: 28 },
  { label: "All", days: null },
] as const;

type State =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "ready"; data: DailyExport; quality: QualityReport | null; origin: string };

function describe(error: unknown): string {
  if (error instanceof DataError || error instanceof SyntaxError) return error.message;
  return error instanceof Error ? error.message : String(error);
}

interface AppProps {
  /** Injected in tests; defaults to the browser's fetch. */
  fetchJson?: (url: string) => Promise<unknown>;
  dataUrl?: string;
  insightsUrl?: string;
}

/** FileReader rather than Blob.text(): the latter is missing from jsdom and older Safari. */
function readText(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error ?? new Error("could not read file"));
    reader.readAsText(file);
  });
}

async function defaultFetchJson(url: string): Promise<unknown> {
  const response = await fetch(url);
  if (!response.ok) throw new Error(`GET ${url} failed: ${response.status}`);
  return response.json();
}

export function App({
  fetchJson = defaultFetchJson,
  dataUrl = DEFAULT_DATA_URL,
  insightsUrl = DEFAULT_INSIGHTS_URL,
}: AppProps) {
  const [state, setState] = useState<State>({ status: "loading" });
  const [source, setSource] = useState<string | null>(null);
  const [range, setRange] = useState<Range>({ kind: "last", days: 28 });

  useEffect(() => {
    let cancelled = false;
    const qualityUrl = qualityUrlFor(dataUrl);
    // The report is optional: without it the charts still work.
    const quality = qualityUrl
      ? fetchJson(qualityUrl)
          .then(parseQualityReport)
          .catch(() => null)
      : Promise.resolve(null);
    Promise.all([fetchJson(dataUrl).then(parseDailyExport), quality])
      .then(([data, report]) => {
        if (!cancelled) setState({ status: "ready", data, quality: report, origin: "sample" });
      })
      .catch((error: unknown) => {
        if (!cancelled) setState({ status: "error", message: describe(error) });
      });
    return () => {
      cancelled = true;
    };
  }, [fetchJson, dataUrl]);

  // Files the viewer picks are parsed in the browser and never uploaded anywhere.
  // A quality report only applies to the daily view picked along with it.
  async function onPickFiles(event: ChangeEvent<HTMLInputElement>) {
    const files = Array.from(event.target.files ?? []);
    if (files.length === 0) return;
    let name = "";
    try {
      let daily: { name: string; data: DailyExport } | null = null;
      let quality: QualityReport | null = null;
      for (const file of files) {
        name = file.name;
        const json: unknown = JSON.parse(await readText(file));
        if (looksLikeQualityReport(json)) quality = parseQualityReport(json);
        else daily = { name, data: parseDailyExport(json) };
      }
      if (!daily) throw new DataError("pick daily.json too; a quality report has nothing to chart");
      setSource(null);
      setRange({ kind: "last", days: 28 });
      setState({ status: "ready", data: daily.data, quality, origin: daily.name });
    } catch (error) {
      setState({ status: "error", message: `${name}: ${describe(error)}` });
    }
  }

  const sources = useMemo(() => (state.status === "ready" ? listSources(state.data) : []), [state]);
  const activeSource = source !== null && sources.includes(source) ? source : (sources[0] ?? null);
  const series = useMemo(
    () => (state.status === "ready" && activeSource ? toSeries(state.data, activeSource) : []),
    [state, activeSource],
  );
  const points = selectRange(series, range);
  // What the From/To inputs show: the chosen days, else the ends of the preset.
  const shown =
    range.kind === "between" ? range : { from: points[0]?.day ?? "", to: points.at(-1)?.day ?? "" };
  const issues =
    state.status === "ready" && state.quality && activeSource
      ? issuesInView(state.quality, activeSource, shown.from, shown.to)
      : null;

  function onPickDay(end: "from" | "to", day: string) {
    // Browsers report "" while a date is being typed or after it is cleared.
    if (day) setRange(editRange(shown, end, day));
  }

  return (
    <main className="page">
      <header className="header">
        <div>
          <h1>Health trends</h1>
          <p className="muted">
            Recovery, sleep and strain from the unified <code>--daily</code> view.{" "}
            {state.status === "ready" && state.origin === "sample" && (
              <strong>Synthetic sample data — not a real person.</strong>
            )}
            {state.status === "ready" && state.origin !== "sample" && (
              <>
                Showing <strong>{state.origin}</strong> (read locally, not uploaded).
              </>
            )}
          </p>
        </div>
        <div className="header-actions">
          {insightsUrl && (
            <a className="file-button" href={insightsUrl}>
              Weekly insights
            </a>
          )}
          <label className="file-button">
            Open daily.json…
            <input type="file" accept="application/json,.json" multiple onChange={onPickFiles} />
          </label>
        </div>
      </header>

      {state.status === "loading" && <p role="status">Loading…</p>}
      {state.status === "error" && (
        <p role="alert" className="error">
          Couldn’t load data: {state.message}
        </p>
      )}

      {state.status === "ready" && activeSource === null && (
        <p role="status">This file has no days with data.</p>
      )}

      {state.status === "ready" && activeSource !== null && (
        <>
          <div className="controls" role="group" aria-label="Filters">
            <label>
              Source{" "}
              <select value={activeSource} onChange={(e) => setSource(e.target.value)}>
                {sources.map((s) => (
                  <option key={s} value={s}>
                    {s}
                  </option>
                ))}
              </select>
            </label>
            <div className="segmented" role="radiogroup" aria-label="Date range">
              {RANGES.map((r) => (
                <button
                  key={r.label}
                  type="button"
                  role="radio"
                  aria-checked={range.kind === "last" && range.days === r.days}
                  onClick={() => setRange({ kind: "last", days: r.days })}
                >
                  {r.label}
                </button>
              ))}
            </div>
            {(["from", "to"] as const).map((end) => (
              <label key={end}>
                {end === "from" ? "From" : "To"}{" "}
                <input
                  type="date"
                  value={shown[end]}
                  min={series[0]?.day}
                  max={series.at(-1)?.day}
                  onChange={(e) => onPickDay(end, e.target.value)}
                />
              </label>
            ))}
          </div>

          <QualityBadges issues={issues} />

          {points.length === 0 ? (
            <p role="status">No data from {activeSource} in these dates.</p>
          ) : (
            <>
              <SummaryTiles summary={summarize(points)} />

              <div className="grid">
                <RecoveryChart points={points} source={activeSource} />
                <StrainChart points={points} />
                <HrvChart points={points} />
                <RestingHrChart points={points} />
                <SleepChart points={points} />
                <RelationshipCharts key={activeSource} points={points} />
              </div>
            </>
          )}
        </>
      )}
    </main>
  );
}
