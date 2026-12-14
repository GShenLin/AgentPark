const NON_COLOR_KEYS = new Set(['image', 'size', 'position', 'repeat', 'blendMode'])
const COLOR_FIELD_RE = /(^color$|background|text|border|primary|secondary|muted|accent|danger|selected|focus|hover|active|title|body)/i
export const PALETTE_COLORS = [
  '#0f172a',
  '#1e293b',
  '#334155',
  '#f8fafc',
  '#94a3b8',
  '#38bdf8',
  '#60a5fa',
  '#6366f1',
  '#a855f7',
  '#ec4899',
  '#f43f5e',
  '#f97316',
  '#eab308',
  '#22c55e',
  '#14b8a6',
  '#000000',
]

type RgbaColor = {
  r: number
  g: number
  b: number
  a: number
}

export function isColorField(groupId: string, key: string, value: unknown) {
  if (NON_COLOR_KEYS.has(key)) return false
  if (groupId === 'font' || /font(?:size)?$/i.test(key)) return false
  const text = String(value ?? '').trim()
  return Boolean(parseColor(text) || COLOR_FIELD_RE.test(`${groupId} ${key}`))
}

export function parseColor(value: string): RgbaColor | null {
  const text = String(value || '').trim()
  if (text.toLowerCase() === 'transparent') {
    return { r: 0, g: 0, b: 0, a: 0 }
  }
  const hex = parseHexColor(text)
  if (hex) return hex
  const match = text.match(/^rgba?\(\s*([.\d]+)\s*,\s*([.\d]+)\s*,\s*([.\d]+)(?:\s*,\s*([.\d]+)\s*)?\)$/i)
  if (!match) return null
  return {
    r: clamp(Number(match[1]), 0, 255),
    g: clamp(Number(match[2]), 0, 255),
    b: clamp(Number(match[3]), 0, 255),
    a: clamp(match[4] == null ? 1 : Number(match[4]), 0, 1),
  }
}

export function parseHexColor(value: string): RgbaColor | null {
  const text = String(value || '').trim()
  const match = text.match(/^#?([0-9a-f]{3}|[0-9a-f]{6})$/i)
  if (!match) return null
  const raw = String(match[1] || '')
  const hex = raw.length === 3
    ? raw.split('').map((item) => `${item}${item}`).join('')
    : raw
  return {
    r: Number.parseInt(hex.slice(0, 2), 16),
    g: Number.parseInt(hex.slice(2, 4), 16),
    b: Number.parseInt(hex.slice(4, 6), 16),
    a: 1,
  }
}

export function rgbaToHex(color: RgbaColor) {
  return `#${hexByte(color.r)}${hexByte(color.g)}${hexByte(color.b)}`
}

export function rgbaCss(color: RgbaColor) {
  return `rgba(${Math.round(color.r)}, ${Math.round(color.g)}, ${Math.round(color.b)}, ${formatAlpha(color.a)})`
}

function hexByte(value: number) {
  return Math.round(clamp(value, 0, 255)).toString(16).padStart(2, '0')
}

function formatAlpha(value: number) {
  return String(Math.round(clamp(value, 0, 1) * 100) / 100)
}

export function clamp(value: number, min: number, max: number) {
  if (!Number.isFinite(value)) return min
  return Math.max(min, Math.min(max, value))
}
