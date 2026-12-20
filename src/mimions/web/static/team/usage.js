// How tokens and cost read on the page (AO-72 BR-6): the same rules as domain/usage.py, both checked against
// tests/fixtures/usage_format.json.

export const UNMEASURED = "không đo được";
export const ESTIMATED = "(ước tính)";
const TOKEN_KEYS = ["input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"];

export function totalTokens(usage) {
  return TOKEN_KEYS.reduce((n, k) => n + (Number(usage?.[k]) || 0), 0);
}

export function formatTokens(count) {
  if (count >= 1_000_000 || Math.round(count / 100) / 10 >= 1000) return `${(count / 1e6).toFixed(1)}M tok`;
  if (count >= 1000) return `${(count / 1e3).toFixed(1)}k tok`;
  return `${count} tok`;
}

export function formatCost(usd) {
  if (!(usd > 0)) return "$0";
  if (usd < 0.01) return "<$0.01";
  return `$${usd.toFixed(2)}`;
}

// No token count from the runtime (AO-69 `unmeasured`, or `unmeasured_runs` of a summary) and nothing counted.
export function isUnmeasured(usage) {
  return Boolean(usage?.unmeasured || usage?.unmeasured_runs) && !totalTokens(usage);
}

export function usageText(usage) {
  return isUnmeasured(usage) ? UNMEASURED : formatTokens(totalTokens(usage));
}

// Cache hit = cache read / (cache read + cache write + input) (AO-77 BR-4); "" when none of the three was counted.
export function cacheHitText(usage) {
  const read = Number(usage?.cache_read_tokens) || 0;
  const sent = read + (Number(usage?.cache_write_tokens) || 0) + (Number(usage?.input_tokens) || 0);
  if (!sent) return "";
  return `cache ${((read / sent) * 100).toFixed(1).replace(".", ",")}%`;
}

export function costText(usage, usd) {
  if (!usd && (usage?.cost_unmeasured || usage?.unmeasured_runs)) return UNMEASURED;
  // a CLI's tokens priced by the office, not a cost it reported (AO-70)
  if (usd && usage?.cost_estimated) return `${formatCost(Number(usd))} ${ESTIMATED}`;
  return formatCost(Number(usd) || 0);
}
