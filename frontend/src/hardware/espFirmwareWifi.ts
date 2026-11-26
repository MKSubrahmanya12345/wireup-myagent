/** Read the Wi-Fi credentials an ESP firmware sketch was compiled with. */

export type EspFirmwareWifi = {
  ssid: string
  password: string
  auth: 'wpa2-psk' | 'open'
}

const STRING = '"(?:\\\\.|[^"\\\\])*"'

function unescapeCString(raw: string): string {
  const body = raw.slice(1, -1)
  return body
    .replace(/\\x([0-9a-fA-F]{2})/g, (_, hex: string) => String.fromCharCode(Number.parseInt(hex, 16)))
    .replace(/\\([0-7]{1,3})/g, (_, octal: string) => String.fromCharCode(Number.parseInt(octal, 8)))
    .replace(/\\(.)/g, (_, char: string) => {
      const escapes: Record<string, string> = { n: '\n', r: '\r', t: '\t', b: '\b', f: '\f', v: '\v', '0': '\0', '\\': '\\', '"': '"', "'": "'" }
      return escapes[char] ?? char
    })
}

function namedLiteral(source: string, name: string): string | undefined {
  const escaped = name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
  const patterns = [
    new RegExp(`(?:static\\s+)?(?:constexpr\\s+)?(?:const\\s+)?(?:char\\s*\\*\\s*|String\\s+)${escaped}\\s*(?:\\[[^\\]]*\\])?\\s*=\\s*(${STRING})`),
    new RegExp(`#\\s*define\\s+${escaped}\\s+(${STRING})`),
  ]
  for (const pattern of patterns) {
    const match = source.match(pattern)
    if (match) return unescapeCString(match[1])
  }
  return undefined
}

function beginLiteral(source: string): { ssid?: string; password?: string } {
  const match = source.match(new RegExp(`WiFi\\s*\\.\\s*begin\\s*\\(\\s*(${STRING})\\s*,\\s*(${STRING})`))
  if (!match) return {}
  return { ssid: unescapeCString(match[1]), password: unescapeCString(match[2]) }
}

/** Return credentials only when the sketch declares them; never guess a password. */
export function readEspFirmwareWifi(source: string): EspFirmwareWifi | null {
  if (!source) return null
  const direct = beginLiteral(source)
  const ssid = namedLiteral(source, 'WIFI_SSID') ?? namedLiteral(source, 'SSID') ?? direct.ssid
  const password = namedLiteral(source, 'WIFI_PASSWORD') ?? namedLiteral(source, 'PASSWORD') ?? direct.password
  if (!ssid || password === undefined) return null
  return { ssid, password, auth: password ? 'wpa2-psk' : 'open' }
}
