import type { ComparisonTable } from "@/shared/api/types";

/**
 * Research page's Quarterly/Annual Financial Statement tables showing up to
 * the last 4 available periods (newest first) without diff or growth columns.
 */

const CRORE_METRICS = new Set([
  "Revenue",
  "Net Profit",
  "EBITDA",
  "Cash",
  "Debt",
  "Free Cash Flow",
  "Operating Cash Flow",
  "Equity",
]);
const PERCENT_METRICS = new Set(["EBITDA Margin", "Operating Margin", "ROE", "ROCE"]);

function formatMetricValue(metric: string, value: number | null | undefined): string {
  if (value == null) return "N/A";
  if (CRORE_METRICS.has(metric))
    return `₹${value.toLocaleString("en-IN", { maximumFractionDigits: 0 })}cr`;
  if (PERCENT_METRICS.has(metric)) return `${value.toFixed(1)}%`;
  if (metric === "EPS") return `₹${value.toFixed(2)}`;
  return value.toFixed(2);
}

export function FinancialComparisonTable({ data }: { data: ComparisonTable }) {
  const labels = data.labels ?? [];
  if (labels.length === 0) {
    return (
      <div className="w-full rounded-lg ring-1 ring-hairline px-5 py-8 text-center text-sm text-ink-muted">
        No financial statements available yet.
      </div>
    );
  }

  return (
    <div className="w-full rounded-lg ring-1 ring-hairline overflow-x-auto">
      <table className="w-full border-collapse">
        <thead>
          <tr className="bg-secondary/50">
            <th className="text-left font-medium text-metric-label pl-4 pr-3 sm:pl-5 py-3 whitespace-nowrap">
              Metric
            </th>
            {labels.map((label, idx) => (
              <th
                key={`${label}-${idx}`}
                className="text-right font-medium text-metric-label px-3 py-3 last:pr-4 sm:last:pr-5 whitespace-nowrap"
              >
                {label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {data.rows.map((row) => (
            <tr key={row.metric} className="hairline-t">
              <td className="text-left text-table-label text-ink-muted pl-4 pr-3 sm:pl-5 py-3.5 whitespace-nowrap">
                {row.metric}
              </td>
              {labels.map((_, idx) => (
                <td
                  key={idx}
                  className={
                    "text-right text-table-value tabular-nums px-3 py-3.5 last:pr-4 sm:last:pr-5 whitespace-nowrap " +
                    (idx === 0 ? "font-medium text-ink" : "text-ink-muted")
                  }
                >
                  {formatMetricValue(row.metric, row.values?.[idx])}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
